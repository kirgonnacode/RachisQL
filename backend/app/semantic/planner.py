import json
from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from typing import Literal
from ..dates import Period, parse_period, fits_report_grain
from ..llm_client import generate_structured
from ..value_resolver import resolve_dictionary_value
from .catalog import (
    Catalog,
    ColumnDimensionAggregate,
    LatestEntityDistribution,
    LatestSnapshotShares,
    Metric,
    MonthlyCount,
    NumericAggregate,
    PeriodEndSnapshot,
    RankedSum,
    ReportSeries,
    SelectableAggregate,
    CurrentCategoryValues,
    LabeledPeriodSeries,
    SnapshotLookup,    
)
from .measure_search import shortlist
from .compiler import SnapshotSelection
from .snapshot_planner import plan_snapshot
import re
from ..config import MAX_ROWS


@dataclass(frozen=True)
class MetricPlan:
    metric_id: str
    period: Period | None
    shape: Literal[
        "value", "dynamics", "daily_series", "ranking", "report_series", "latest_report",
        "year_end_snapshot", "quarter_end_snapshot", "weekly_labeled_series", "monthly_labeled_series", "yearly_labeled_series", "snapshot_lookup",
    ]
    dimension_values: tuple[str, ...] = ()
    measure_key: str | None = None
    filter_value: str | None = None
    top_n: int | None = None
    series_keys: tuple[str, ...] = ()
    selection: SnapshotSelection | None = None    


_SYSTEM = """
Выбери одну метрику каталога, если она полностью отвечает на вопрос.
Учитывай описание, фиксированные фильтры, колонки результата и период.
monthly_count считает строки по месяцам с указанными фильтрами и группировкой.
latest_snapshot_per_month возвращает колонки всех строк последнего среза
каждого месяца. Запрос распределения за год подходит, если именно такой
помесячный результат предусмотрен описанием выбранной метрики.

Верни JSON с полями metric_id и shape. Для числового агрегата value означает
одно значение за один месяц. Для dynamics используй детализацию выбранной
метрики. У latest_entity_distribution это отчётные даты: на каждую дату
возвращается число сущностей отдельно по каждой категории. Если пользователь
просит группировку или фильтр, которых метрика не поддерживает, верни unsupported.
Если ни одна метрика полностью не подходит или выбор неоднозначен,
верни {"metric_id": null, "shape": "unsupported"}.
""".strip()


_NUMERIC_RULES = """
Для numeric_aggregate выбери метрику, только если её мера и операция
полностью отвечают на вопрос. Измерение dimension задаёт доступный фильтр.
Для value требуется одно значение измерения и один месяц.
Для dynamics укажи все явно запрошенные значения измерения в порядке вопроса.

Добавь в JSON поле dimension_values — массив строк. Названия приводи
в именительном падеже, сохраняй их смысл и уровень детализации.
Не подменяй значения самостоятельно: сопоставление выполняет словарь.
Если нельзя учесть все значения, период, товар или другое условие вопроса,
верни {"metric_id": null, "shape": "unsupported", "dimension_values": []}.
Для метрик других типов передавай пустой массив.
""".strip()


def _metric_card(metric: Metric, catalog: Catalog, *, daily: bool = False) -> dict:
    card = metric.model_dump(include={"id", "name", "description", "synonyms", "calculation"})
    if isinstance(metric, MonthlyCount):
        card["granularity"] = "По календарным месяцам"
        card["filters"] = metric.filters
        card["group_by"] = [item.label for item in metric.group_by]
        card["output"] = [metric.period_label, *card["group_by"], metric.value_label]
    elif isinstance(metric, (NumericAggregate, SelectableAggregate)):
        if daily:
            card["granularity"] = "Одна точка на календарный день для каждого выбранного региона или значения измерения."
            card["operation"] = "Прочитать готовое дневное значение выбранного показателя."
        else:
            card["granularity"] = "Для dynamics — по календарным месяцам"
            card["operation"] = metric.operation
        card["dimension"] = catalog.dimensions[metric.dimension].label
        if isinstance(metric, SelectableAggregate):
            card["measures"] = {
                key: item.description or item.label
                for key, item in metric.measures.items()
            }
        else:
            card["measure"] = metric.measure.label
    elif isinstance(metric, ColumnDimensionAggregate):
        card["granularity"] = "Для dynamics — по календарным месяцам"
        dimension = catalog.column_dimensions[metric.dimension]
        card["operation"] = metric.operation
        card["measure"] = metric.value_label
        card["dimension"] = dimension.label
        card["exact_filter"] = metric.filter_label
    elif isinstance(metric, RankedSum):
        card["operation"] = "sum"
        card["group_by"] = metric.group.label
        card["measure"] = metric.measure.label
        card["shape"] = "ranking"
    elif isinstance(metric, ReportSeries):
        card["operation"] = "sum_by_report_date"
        if metric.exact_filter is not None:
            card["exact_filter"] = metric.exact_filter.label        
        card["series"] = {
            key: {"label": item.label, "filters": item.filters}
            for key, item in metric.series.items()
        }
        for key, item in metric.series.items():
            if item.role is not None:
                card["series"][key]["role"] = item.role        
    elif isinstance(metric, LabeledPeriodSeries):
        operations = {
            "direct": "Прочитать готовые значения строки.",
            "sum": "Сложить значения внутри одной точки по полному ключу.",
            "single_non_null": "Взять единственное непустое значение каждого показателя внутри точки.",
        }
        card["operation"] = operations[metric.point_operation]
        card["axes"] = list(metric.axes)
        card["dimensions"] = [item.label for item in metric.dimensions]
        card["series"] = {
            key: item.label for key, item in metric.series.items()
        }        
    elif isinstance(metric, PeriodEndSnapshot):
        card["operation"] = (
            "Для каждого календарного года или квартала выбрать последнюю "
            "доступную строку внутри запрошенного интервала. Вернуть фактическую "
            "дату этой строки и значения всех выбранных показателей из неё."
        )
        card["series"] = {
            key: item.label for key, item in metric.series.items()
        }
    elif isinstance(metric, CurrentCategoryValues):
        card["shape"] = "value"
        card["operation"] = (
            f"Одна строка ответа соответствует категории «{metric.category.label}» "
            f"и содержит показатель «{metric.value.label}». "
            "Выбирай расчёт, только если вопрос требует разбивку именно "
            "по этой категории. Совпадения одного показателя недостаточно."
        )
        if catalog.datasets[metric.dataset].time_column is not None:
            card["snapshot"] = "Все строки на общую максимальную отчётную дату таблицы."
        card["category"] = metric.category.label
        card["value"] = metric.value.label
        card["output"] = [metric.category.label, metric.value.label]
    elif isinstance(metric, SnapshotLookup):
        card["operation"] = (
            "Прочитать готовое значение на последнюю общую отчётную дату "
            "таблицы внутри указанного календарного года. Фильтры применяются "
            "после выбора даты."
        )
        card["entity"] = metric.entity.label
        card["dimensions"] = [item.label for item in metric.dimensions]
        card["value"] = metric.value.label
        card["lower_is_better"] = metric.lower_is_better        
    elif isinstance(metric, LatestSnapshotShares):
        card["shape"] = "value"
        card["operation"] = (
            "Взять одну строку с максимальной загруженной отчётной датой. "
            "Для каждой категории вычислить процент от суммы всех указанных категорий "
            "и округлить до двух знаков. Вернуть одну строку со всеми долями."
        )
        card["output"] = [item.label for item in metric.columns]        
    elif isinstance(metric, LatestEntityDistribution):
        card["shape"] = "dynamics"
        card["granularity"] = "По фактическим отчётным датам, отдельно по каждой категории"
        card["operation"] = (
            "Для каждой сущности выбрать последнюю запись за период. "
            "Посчитать сущности по отчётной дате и категории последней записи."
        )
        card["category"] = metric.category.label
        card["output"] = [metric.period_label, metric.category.label, metric.value_label]        
    else:
        card["output"] = [metric.period_label, *(item.label for item in metric.columns)]
    return card


def _period_fields(period: Period | None) -> dict[str, str]:
    if period is None:
        return {"period_scope": "Вся доступная история, без ограничения по датам"}
    if period.latest_loaded:
        return {"snapshot": "Текущее доступное состояние источника"}
    return {
        "period_start": period.start.isoformat(),
        "period_end": period.end.isoformat(),
    }


async def _matches_requested_category(
    question: str,
    catalog: Catalog,
    metric: CurrentCategoryValues,
) -> bool:
    labels = sorted({
        item.category.label
        for item in catalog.metrics
        if isinstance(item, CurrentCategoryValues)
    })
    raw = await generate_structured(
        system=(
            "Определи, по какому признаку пользователь хочет разделить результат "
            "на строки. Выбери одно измерение из списка по смыслу вопроса. "
            "Если нужен один общий итог, нужного измерения нет среди вариантов "
            "или выбор неоднозначен, верни null."
        ),
        prompt=json.dumps(
            {"question": question, "dimensions": labels},
            ensure_ascii=False,
        ),
        schema={
            "type": "object",
            "properties": {"dimension": {"enum": [*labels, None]}},
            "required": ["dimension"],
            "additionalProperties": False,
        },
    )
    decision = json.loads(raw)
    return (
        isinstance(decision, dict)
        and decision.get("dimension") == metric.category.label
    )


async def _verify_plan(
    question: str,
    today: date,
    catalog: Catalog,
    metric: Metric,
    plan: MetricPlan,
    resolved_filters: dict[str, str],
    snapshot_evidence: list[dict[str, str]] | None = None,    
) -> bool:
    if isinstance(metric, CurrentCategoryValues):
        if not await _matches_requested_category(question, catalog, metric):
            return False    
    card = _metric_card(metric, catalog, daily=plan.shape == "daily_series")
    if isinstance(metric, SelectableAggregate):
        card.pop("measures")
        option = metric.measures[plan.measure_key]
        card["measure"] = option.description or option.label
    if isinstance(metric, (ReportSeries, PeriodEndSnapshot, LabeledPeriodSeries)):
        card["series"] = {
            key: card["series"][key] for key in plan.series_keys
        }
        
    payload = {
        "question": question,
        "today": today.isoformat(),
        "module": catalog.module,
        "metric": card,
        "shape": plan.shape,
        **_period_fields(plan.period),
        "resolved_filters": resolved_filters,
    }
    if isinstance(metric, ReportSeries):
        payload["report_output"] = {
            "rows": (
                "Одна строка за последнюю отчётную дату внутри выбранного периода."
                if plan.shape == "latest_report"
                else "Одна строка на каждую отчётную дату внутри выбранного периода."
            ),
            "values": [metric.series[key].label for key in plan.series_keys],
        }    
    if isinstance(metric, SnapshotLookup):
        selection = plan.selection
        if selection is None:
            return False

        dataset = catalog.datasets[metric.dataset]
        labels = {
            item.column: item.label
            for item in [metric.entity, *metric.dimensions, metric.value]
        }
        labels[dataset.time_column] = metric.period_label

        payload["output"] = [labels[key] for key in selection.fields]
        payload["snapshot_filters"] = snapshot_evidence or []
        fixed_columns = {column for column, _ in selection.filters}
        payload["row_grain_after_filters"] = [
            field.label
            for field in [metric.entity, *metric.dimensions]
            if field.column not in fixed_columns
        ]        
        payload["ranking"] = selection.ranking
        payload["top_n"] = plan.top_n
        payload["filter_check"] = (
            "Для каждого snapshot_filters проверь по исходному вопросу поле, "
            "цитату и найденное значение. Допускай падежную форму и сокращение, "
            "если смысл совпадает. Отклони план, если потерян фильтр, добавлено "
            "другое условие или изменён объект. Для топа проверь направление "
            "и запрошенное количество. row_grain_after_filters показывает, "
            "по каким полям могут различаться строки после точных фильтров. "
            "Сверь эти поля с нужной детализацией ответа. Отклони план, если "
            "он добавляет незапрошенную разбивку или фиксирует поле, "
            "по которому пользователь запросил разные значения."
        )    
    if isinstance(metric, RankedSum):
        payload["top_n"] = plan.top_n    
    if isinstance(metric, ColumnDimensionAggregate):
        payload["exact_filter"] = {
            "label": metric.filter_label,
            "value": plan.filter_value,
        }
    if isinstance(metric, ReportSeries) and metric.exact_filter is not None:
        payload["exact_filter"] = {
            "label": metric.exact_filter.label,
            "value": plan.filter_value,
            "operation": "Точное равенство одному значению",
        }        
    raw = await generate_structured(
        system=(
            "Проверь, полностью ли предложенный расчёт отвечает на исходный вопрос. "
            "Сверь объект, показатель, операцию, детализацию, даты и все фильтры. "
            "resolved_filters показывает соответствие названий из запроса значениям "
            "справочника проекта. Учитывай допустимое сопоставление названий. "
            "Если выбран другой объект или показатель, потеряно условие, добавлено "
            "лишнее ограничение либо расчёт объясняет только часть вопроса, верни "
            "approved=false. При сомнении также верни false."
            "\nВ resolved_filters ключ — название из вопроса, значение — его "
            "каноническое обозначение для выбранного справочника проекта. "
            "Считай указанную пару подтверждённым соответствием при проверке фильтра. "
            "Отдельно проверь вид показателя, операцию, объект, период и остальные условия."
            "\nПроверяй, какие данные вернёт расчёт. "
            "Учитывай вместе фиксированные условия metric.filters и значения "
            "из resolved_filters. Пустой resolved_filters допустим, когда все "
            "запрошенные условия уже заданы метрикой. Если выбран один месяц "
            "и группировка идёт по категории с единственным фиксированным значением, "
            "дата и категория в выводе совместимы с запросом одного итога. "
            "Для запроса графика проверь, что расчёт даёт нужную временную ось, "
            "показатель и все запрошенные ряды. Отрисовку выполняет следующий этап. "
            "Если не учтён запрошенный фильтр или выбран другой показатель, отклони план."
            "\nДля report_output сравни с вопросом число запрошенных отчётов "
            "и состав показателей. Выбранная именная серия сама может задавать "
            "запрошенную категорию. Для структуры по категориям общий итог "
            "является дополнительной серией и требует отдельного запроса."            
        ),
        prompt=json.dumps(payload, ensure_ascii=False),
        schema={
            "type": "object",
            "properties": {"approved": {"type": "boolean"}},
            "required": ["approved"],
            "additionalProperties": False,
        },
    )
    decision = json.loads(raw)
    if (
        not isinstance(decision, dict)
        or set(decision) != {"approved"}
        or type(decision["approved"]) is not bool
    ):
        raise ValueError("Invalid metric verification response")
    return decision["approved"]


async def _plan_time_series(
    question: str,
    today: date,
    catalog: Catalog,
    metrics: list[PeriodEndSnapshot | LabeledPeriodSeries],
    period: Period | None,
    shapes: dict[str, str],
) -> MetricPlan | None:
    candidates = {metric.id: metric for metric in metrics}
    keys = sorted({key for metric in metrics for key in metric.series})
    scope = "all_history" if period is None else "calendar_interval"

    raw = await generate_structured(
        system=(
            "Выбери одну метрику для запрошенной динамики. Для каждой метрики "
            "указаны операция, форма результата и доступные серии. "
            "У period_end_snapshot берётся последний доступный срез каждого "
            "года или квартала. У labeled_period_series читается готовая отчётная "
            "ось с указанными измерениями. Выбери все и только запрошенные "
            "показатели одной метрики в порядке вопроса. Если требуется фильтр "
            "по значению категории, дополнительная группировка или другая "
            "операция, которую карточка не поддерживает, верни metric_id=null "
            "и series_keys=[]. Определи временной охват исходного вопроса: "
            "calendar_interval для любого ограничения датами, all_history для "
            "всего доступного ряда без ограничения, unclear при неоднозначности."
        ),
        prompt=json.dumps(
            {
                "question": question,
                "today": today.isoformat(),
                "module": catalog.module,
                "metrics": [
                    {**_metric_card(metric, catalog), "shape": shapes[metric.id]}
                    for metric in metrics
                ],
            },
            ensure_ascii=False,
        ),
        schema={
            "type": "object",
            "properties": {
                "metric_id": {"enum": [*candidates, None]},
                "series_keys": {"type": "array", "items": {"enum": keys}},
                "time_scope": {
                    "enum": ["calendar_interval", "all_history", "unclear"]
                },
            },
            "required": ["metric_id", "series_keys", "time_scope"],
            "additionalProperties": False,
        },
    )
    result = json.loads(raw)
    if not isinstance(result, dict) or result.get("time_scope") != scope:
        return None

    metric_id = result.get("metric_id")
    if not isinstance(metric_id, str) or metric_id not in candidates:
        return None

    metric = candidates[metric_id]
    selected = result.get("series_keys")
    if not isinstance(selected, list) or not selected:
        return None
    if any(not isinstance(key, str) or key not in metric.series for key in selected):
        return None
    if len(selected) != len(set(selected)):
        return None

    plan = MetricPlan(
        metric_id=metric.id,
        period=period,
        shape=shapes[metric_id],
        series_keys=tuple(selected),
    )
    if await _verify_plan(question, today, catalog, metric, plan, {}):
        return plan
    return None


_HOST_LABEL = r"[^\W_](?:[\w-]{0,61}[^\W_])?"
_HOSTNAME = re.compile(
    rf"(?:{_HOST_LABEL}\.)+(?:[^\W\d_]{{2,63}}|xn--[a-zA-Z0-9-]+)"
)


def _report_filter_scope(
    question: str,
    catalog: Catalog,
) -> tuple[list[Metric], str | None]:
    filtered = [
        metric
        for metric in catalog.metrics
        if isinstance(metric, ReportSeries) and metric.exact_filter is not None
    ]
    if not filtered:
        return catalog.metrics, None

    values = set()
    for token in re.findall(r"""[^\s,;«»"'()]+""", question):
        token = token.rstrip(".!?")
        if "://" in token:
            return [], None
        if _HOSTNAME.search(token):
            if "_" in token or len(token) > 253 or not _HOSTNAME.fullmatch(token):
                return [], None
            values.add(token)

    if len(values) == 1:
        return filtered, values.pop()
    if values:
        return [], None
    return [metric for metric in catalog.metrics if metric not in filtered], None


def _valid_report_keys(metric: ReportSeries, keys: object) -> bool:
    return (
        isinstance(keys, list)
        and bool(keys)
        and all(isinstance(key, str) and key in metric.series for key in keys)
        and len(keys) == len(set(keys))
    )


async def _clarify_report_keys(question: str, metric: ReportSeries) -> list[str]:
    series = {
        key: {"label": item.label, "role": item.role, "filters": item.filters}
        for key, item in metric.series.items()
    }
    raw = await generate_structured(
        system=(
            "Выбери серии одной отчётной метрики для исходного вопроса. "
            "Верни ключи всех и только запрошенных серий. Если названы конкретные "
            "категории, сохрани их порядок в вопросе. Для разбивки по всем "
            "категориям сохрани порядок карточки и включи только составляющие. "
            "Общий итог добавляй только по явному запросу. Если набор серий "
            "не позволяет точно ответить на вопрос, верни пустой список."
        ),
        prompt=json.dumps(
            {
                "question": question,
                "metric": metric.name,
                "description": metric.description,
                "series": series,
            },
            ensure_ascii=False,
        ),
        schema={
            "type": "object",
            "properties": {
                "series_keys": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(series)},
                },
            },
            "required": ["series_keys"],
            "additionalProperties": False,
        },
    )
    answer = json.loads(raw)
    if not isinstance(answer, dict) or set(answer) != {"series_keys"}:
        return []
    keys = answer["series_keys"]
    return keys if _valid_report_keys(metric, keys) else []


async def plan_metric(question: str, catalog: Catalog, *, today: date) -> MetricPlan | None:
    eligible, report_filter = _report_filter_scope(question, catalog)
    if not eligible:
        return None    
    period = parse_period(question, today, include_latest=True)

    text = question.casefold()
    grain_patterns = {
        "week": r"\b(?:по\s+неделям|еженедельно)\b",
        "month": r"\b(?:по\s+месяцам|помесячно|ежемесячно)\b",
        "quarter": r"\b(?:по\s+кварталам|поквартально|ежеквартально)\b",
        "year": r"\b(?:по\s+годам|ежегодно)\b",
        "day": r"\b(?:по\s+дням|по\s+суткам|ежедневно|посуточно|за\s+каждый\s+день)\b",        
    }
    grains = [key for key, pattern in grain_patterns.items() if re.search(pattern, text)]

    snapshot_metrics = [
        metric for metric in eligible if isinstance(metric, SnapshotLookup)
    ]
    if (
        snapshot_metrics
        and not grains
        and period is not None
        and not period.as_of
        and not period.latest_loaded
        and not period.rolling_months
        and period.start == date(period.start.year, 1, 1)
        and period.end == date(period.start.year, 12, 31)
    ):
        decision = await plan_snapshot(question, period, catalog, snapshot_metrics)
        if decision is not None:
            plan = MetricPlan(
                metric_id=decision.metric.id,
                period=period,
                shape="snapshot_lookup",
                selection=decision.selection,
                top_n=decision.top_n,
            )
            if await _verify_plan(
                question, today, catalog, decision.metric, plan, {},
                snapshot_evidence=decision.evidence,
            ):
                return plan

    daily = "day" in grains
    if daily and (len(grains) != 1 or period is None or period.as_of or period.latest_loaded):
        return None    

    if not daily and len(grains) == 1 and (period is None or not (period.as_of or period.latest_loaded)):
        grain = grains[0]
        time_limit = re.search(
            r"\b(?:19\d{2}|20\d{2}|после|до|начиная|раньше|позже|"
            r"прошл\w*|предыдущ\w*|текущ\w*|будущ\w*)\b"
            r"|\bза\s+последн\w*\b"
            r"|\b(?:с|со)\s+(?:\d|январ|феврал|март|апрел|ма[йя]|июн|"
            r"июл|август|сентябр|октябр|ноябр|декабр|весн|лет[ао]|осен|зим)",
            text,
        )
        if period is not None or not time_limit:
            labeled_shapes = {
                "week": "weekly_labeled_series",
                "month": "monthly_labeled_series",
                "year": "yearly_labeled_series",
            }
            snapshot_shapes = {
                "year": "year_end_snapshot",
                "quarter": "quarter_end_snapshot",
            }
            time_metrics = []
            shapes = {}
            for metric in eligible:
                if isinstance(metric, LabeledPeriodSeries):
                    if grain not in metric.axes or not fits_report_grain(period, grain):
                        continue
                    shape = labeled_shapes[grain]
                elif isinstance(metric, PeriodEndSnapshot) and grain in snapshot_shapes:
                    shape = snapshot_shapes[grain]
                else:
                    continue
                time_metrics.append(metric)
                shapes[metric.id] = shape

            if time_metrics:
                plan = await _plan_time_series(
                    question, today, catalog, time_metrics, period, shapes
                )
                if plan is not None:
                    return plan

    if period is None or period.as_of:
        return None
    full_months = (
        period.start.day == 1
        and period.end.day == monthrange(period.end.year, period.end.month)[1]
    )

    cards = []
    candidates: dict[str, Metric] = {}
    allowed_measures: dict[str, dict[str, str]] = {}

    for metric in eligible:
        if daily and not (
            isinstance(metric, SelectableAggregate) and metric.daily_label is not None
        ):
            continue        
        if isinstance(metric, (PeriodEndSnapshot, LabeledPeriodSeries, SnapshotLookup)):
            continue   
        if isinstance(metric, (LatestSnapshotShares, CurrentCategoryValues)) != period.latest_loaded:
            continue
        if (
            not period.latest_loaded
            and not daily
            and not full_months
            and not isinstance(metric, (ReportSeries, LatestEntityDistribution))
        ):
            continue
        card = _metric_card(metric, catalog, daily=daily)
        if isinstance(metric, SelectableAggregate):
            measures = shortlist(question, card["measures"])
            if not measures:
                continue
            card["measures"] = measures
            allowed_measures[metric.id] = measures

        cards.append(card)
        candidates[metric.id] = metric

    if not candidates:
        return None

    metric_ids = list(candidates)
    schema = {
        "type": "object",
        "properties": {
            "metric_id": {"enum": [*metric_ids, None]},
            "shape": {"type": "string", "enum": ["value", "dynamics", "unsupported"]},
        },
        "required": ["metric_id", "shape"],
        "additionalProperties": False,
    }
    has_numeric = any(
        isinstance(metric, (NumericAggregate, SelectableAggregate, ColumnDimensionAggregate))
        for metric in candidates.values()
    )
    system = _SYSTEM
    if period.latest_loaded:
        system += (
            "\nДля latest_snapshot_shares выбирай shape=value, если нужны доли "
            "всех перечисленных категорий на последнем загруженном срезе. "
            "Запрос динамики, абсолютных количеств, отдельного фильтра или "
            "конкретной календарной даты требует другого расчёта."
            "\nДля current_category_values выбирай shape=value, когда нужны "
            "готовые значения по всем категориям текущего состояния. "
            "Доли, динамика, рейтинг и запрос одной выбранной категории "
            "требуют другого расчёта."
        )    
    if has_numeric:
        schema["properties"]["dimension_values"] = {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        }
        schema["required"].append("dimension_values")
        system = f"{_SYSTEM}\n\n{_NUMERIC_RULES}"
    measure_keys = sorted({
        key
        for measures in allowed_measures.values()
        for key in measures
    })
    if measure_keys:
        schema["properties"]["measure_key"] = {"enum": [*measure_keys, None]}
        schema["required"].append("measure_key")
        system += (
            "\nДля selectable_aggregate действуют те же правила периода, формы "
            "и dimension_values, что для numeric_aggregate. Выбери один measure_key "
            "из measures выбранной метрики. Сверь и объект, и смысл показателя. "
            "Если запрошено несколько показателей или подходящего варианта нет, "
            "верни unsupported. Для других типов и для unsupported укажи "
            "measure_key=null."
        )
    if any(isinstance(metric, ColumnDimensionAggregate) for metric in candidates.values()):
        schema["properties"]["filter_value"] = {"type": ["string", "null"]}
        schema["required"].append("filter_value")
        system += (
            "\nДля column_dimension_aggregate перечисли запрошенные территории "
            "в dimension_values. В filter_value скопируй из вопроса одно точное "
            "значение фильтра exact_filter, сохраняя точки и нули. "
            "Один итог за один месяц имеет shape=value, ряд по месяцам — dynamics. "
            "Если точное значение отсутствует, запрошены несколько кодов или "
            "расчёт требует нескольких метрик, верни unsupported. "
            "Для остальных типов и для unsupported передавай filter_value=null."
        )
    if any(isinstance(metric, RankedSum) for metric in candidates.values()):
        schema["properties"]["shape"]["enum"].append("ranking")
        schema["properties"]["top_n"] = {
            "anyOf": [
                {"type": "integer", "minimum": 1, "maximum": MAX_ROWS},
                {"type": "null"},
            ]
        }
        schema["required"].append("top_n")
        system += (
            "\nranked_sum возвращает группы с наибольшей суммой за весь период. "
            "Выбирай shape=ranking и top_n из вопроса. Для единственного лидера "
            "top_n=1. Если количество не определено или превышает допустимый предел, "
            "верни unsupported. Рейтинг по неделям, динамика лидеров, доли и "
            "дополнительные фильтры требуют другого расчёта. Для остальных решений "
            "передавай top_n=null."
        )
    available_series = sorted({
        key
        for metric in candidates.values()
        if isinstance(metric, ReportSeries)
        for key in metric.series
    })
    if available_series:
        schema["properties"]["shape"]["enum"].extend(["report_series", "latest_report"])
        schema["properties"]["series_keys"] = {
            "type": "array",
            "items": {"type": "string", "enum": available_series},
        }
        schema["required"].append("series_keys")
        system += (
            "\nreport_series суммирует выбранные показатели отдельно на каждую "
            "дату готового отчёта. Для динамики выбирай shape=report_series. "
            "Если спрашивают, сколько за одну указанную отчётную неделю, "
            "выбери latest_report: нужен один отчёт внутри заданных дат. "
            "Для последнего отчёта за период также выбирай latest_report. "
            "Если нужны точки по нескольким неделям, выбери report_series. "
            "Для метрики без ролей перечисли в series_keys все и только "
            "запрошенные серии. Для остальных типов "
            "и unsupported передавай series_keys=[]. "
            "Единый итог за несколько отчётных недель требует другого расчёта."
            "\nПоле series_keys зависит от типа выбранной метрики. "
            "Для latest_entity_distribution категории берутся из данных, "
            "поэтому передавай series_keys=[]. Именованные серии из карточки "
            "другой метрики сюда не переносятся."            
        )
        if any(
            isinstance(candidate, ReportSeries)
            and any(item.role is not None for item in candidate.series.values())
            for candidate in candidates.values()
        ):
            schema["properties"]["series_mode"] = {
                "enum": ["total", "breakdown", "total_and_breakdown", "named", None]
            }
            schema["required"].append("series_mode")
            system += (
                "\nДля выбранной report_series с ролями укажи series_mode. "
                "Для общего количества выбери total. Для структуры или "
                "распределения по всем категориям выбери breakdown. "
                "Этот режим выводит все составляющие. Выбирай total_and_breakdown "
                "только если пользователь отдельно попросил показать также общий "
                "итог. Для этих трёх режимов "
                "передавай series_keys=[]: состав колонок задаёт каталог. "
                "Если пользователь явно назвал конкретные серии, выбери named "
                "и перечисли только их ключи в порядке вопроса. "
                "Например, один указанный уровень — это named. "
                "Если нужны проценты, а метрика возвращает только количества, "
                "выбери unsupported. Для report_series без ролей перечисли "
                "в series_keys ключи запрошенных серий из выбранной карточки. "
                "Если в вопросе названы две категории, перечисли оба ключа. "
                "При наличии поля series_mode для такого выбора укажи named. "
                "Для остальных типов метрик и unsupported укажи series_mode=null, "
                "если это поле присутствует в схеме."
            )        
    if daily:
        schema["properties"]["shape"]["enum"] = ["daily_series", "unsupported"]
        system += (
            "\nДля этого запроса нужна детализация по календарным дням. "
            "Выбирай daily_series для готового дневного показателя. "
            "Укажи запрошенные значения измерения и ключ показателя. "
            "Если показатель или фильтры не подходят, верни unsupported."
        )        
    prompt = json.dumps(
        {
            "module": catalog.module,
            "metrics": cards,
            **_period_fields(period),
            "question": question,
        },
        ensure_ascii=False,
    )
    raw = await generate_structured(system=system, prompt=prompt, schema=schema)
    result = json.loads(raw)
    if not isinstance(result, dict) or set(result) != set(schema["required"]):
        raise ValueError("Invalid metric decision fields")

    metric_id = result["metric_id"]
    shape = result["shape"]
    values = result.get("dimension_values", [])
    if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
        raise ValueError("Invalid dimension values")

    if metric_id is None and shape == "unsupported":
        return None
    if shape == "unsupported":
        raise ValueError("Unsupported decision must have a null metric id")    
    if metric_id not in metric_ids or shape not in schema["properties"]["shape"]["enum"]:
        raise ValueError("Invalid metric id or shape")
    if shape == "value" and (period.start.year, period.start.month) != (period.end.year, period.end.month):
        return None

    metric = candidates[metric_id]
    if isinstance(metric, (LatestSnapshotShares, CurrentCategoryValues)) and shape != "value":
        return None 
       
    raw_series = result.get("series_keys", [])
    mode = result.get("series_mode")

    if isinstance(metric, ReportSeries):
        if shape not in ("report_series", "latest_report"):
            return None

        has_roles = any(item.role is not None for item in metric.series.values())
        role_modes = {
            "total": ("total",),
            "breakdown": ("part",),
            "total_and_breakdown": ("total", "part"),
        }

        if has_roles and isinstance(mode, str) and mode in role_modes:
            roles = role_modes[mode]
            if raw_series == [] and all(
                any(item.role == role for item in metric.series.values())
                for role in roles
            ):
                raw_series = [
                    key for key, item in metric.series.items()
                    if item.role in roles
                ]
            else:
                raw_series = []
        elif mode != "named" and (has_roles or mode is not None):
            raw_series = []

        if not _valid_report_keys(metric, raw_series):
            raw_series = await _clarify_report_keys(question, metric)
            if not raw_series:
                return None
    else:
        if not isinstance(raw_series, list) or any(
            not isinstance(key, str) for key in raw_series
        ):
            raise ValueError("Invalid report series keys")
        if raw_series or mode is not None or shape in ("report_series", "latest_report"):
            return None
    top_n = result.get("top_n")
    if isinstance(metric, RankedSum):
        if shape != "ranking" or type(top_n) is not int or not 1 <= top_n <= MAX_ROWS:
            return None
    elif top_n is not None or shape == "ranking":
        return None    
    measure_key = result.get("measure_key")
    if isinstance(metric, SelectableAggregate):
        if (
            not isinstance(measure_key, str)
            or measure_key not in allowed_measures[metric_id]
        ):
            return None
    elif measure_key is not None:
        return None

    filter_value = result.get("filter_value")
    if isinstance(metric, ColumnDimensionAggregate):
        if not isinstance(filter_value, str) or not filter_value.strip():
            return None
        filter_value = filter_value.strip()
        literal = rf"(?<![\w.]){re.escape(filter_value)}(?!\w|\.\w)"
        if re.search(literal, question) is None:
            return None
    elif filter_value is not None:
        return None

    resolved_filters: dict[str, str] = {}
    numeric = isinstance(
        metric, (NumericAggregate, SelectableAggregate, ColumnDimensionAggregate)
    )
    if numeric:
        if not values:
            return None

        if isinstance(metric, ColumnDimensionAggregate):
            dimension = catalog.column_dimensions[metric.dimension]
        else:
            dimension = catalog.dimensions[metric.dimension]

        for value in values:
            value = value.strip()
            if not value:
                return None
            canonical = resolve_dictionary_value(dimension.dictionary, value)
            if not canonical:
                return None
            if isinstance(metric, ColumnDimensionAggregate):
                if canonical not in catalog.column_dimensions[metric.dimension].columns:
                    return None
            resolved_filters[value] = canonical
    elif values:
        return None

    dimension_values = tuple(dict.fromkeys(resolved_filters.values()))
    if numeric and shape == "value" and len(dimension_values) != 1:
        return None

    plan = MetricPlan(
        metric_id=metric_id,
        period=period,
        shape=shape,
        dimension_values=dimension_values,
        measure_key=measure_key,
        filter_value=report_filter if report_filter is not None else filter_value,
        top_n=top_n,
        series_keys=tuple(raw_series),        
    )
    if await _verify_plan(question, today, catalog, metric, plan, resolved_filters):
        return plan
    return None