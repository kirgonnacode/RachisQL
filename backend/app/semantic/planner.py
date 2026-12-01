import json
from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from typing import Literal
from ..dates import Period, parse_period
from ..llm_client import generate_structured
from ..value_resolver import resolve_dictionary_value
from .catalog import Catalog, Metric, MonthlyCount, NumericAggregate, SelectableAggregate, ColumnDimensionAggregate, RankedSum, ReportSeries, LatestEntityDistribution
from .measure_search import shortlist
import re
from ..config import MAX_ROWS


@dataclass(frozen=True)
class MetricPlan:
    metric_id: str
    period: Period
    shape: Literal["value", "dynamics", "ranking", "report_series", "latest_report"]
    dimension_values: tuple[str, ...] = ()
    measure_key: str | None = None
    filter_value: str | None = None
    top_n: int | None = None
    series_keys: tuple[str, ...] = ()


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


def _metric_card(metric: Metric, catalog: Catalog) -> dict:
    card = metric.model_dump(include={"id", "name", "description", "synonyms", "calculation"})
    if isinstance(metric, MonthlyCount):
        card["granularity"] = "По календарным месяцам"
        card["filters"] = metric.filters
        card["group_by"] = [item.label for item in metric.group_by]
        card["output"] = [metric.period_label, *card["group_by"], metric.value_label]
    elif isinstance(metric, (NumericAggregate, SelectableAggregate)):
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
        card["series"] = {
            key: {"label": item.label, "filters": item.filters}
            for key, item in metric.series.items()
        }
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


async def _verify_plan(
    question: str,
    today: date,
    catalog: Catalog,
    metric: Metric,
    plan: MetricPlan,
    resolved_filters: dict[str, str],
) -> bool:
    card = _metric_card(metric, catalog)
    if isinstance(metric, SelectableAggregate):
        card.pop("measures")
        option = metric.measures[plan.measure_key]
        card["measure"] = option.description or option.label
    if isinstance(metric, ReportSeries):
        card["series"] = {
            key: card["series"][key] for key in plan.series_keys
        }
        
    payload = {
        "question": question,
        "today": today.isoformat(),
        "module": catalog.module,
        "metric": card,
        "shape": plan.shape,
        "period_start": plan.period.start.isoformat(),
        "period_end": plan.period.end.isoformat(),
        "resolved_filters": resolved_filters,
    }
    if isinstance(metric, RankedSum):
        payload["top_n"] = plan.top_n    
    if isinstance(metric, ColumnDimensionAggregate):
        payload["exact_filter"] = {
            "label": metric.filter_label,
            "value": plan.filter_value,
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


async def plan_metric(question: str, catalog: Catalog, *, today: date) -> MetricPlan | None:
    period = parse_period(question, today)
    if period is None or period.as_of:
        return None
    full_months = (
        period.start.day == 1
        and period.end.day == monthrange(period.end.year, period.end.month)[1]
    )

    cards = []
    candidates: dict[str, Metric] = {}
    allowed_measures: dict[str, dict[str, str]] = {}

    for metric in catalog.metrics:
        if not full_months and not isinstance(metric, (ReportSeries, LatestEntityDistribution)):
            continue
        card = _metric_card(metric, catalog)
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
            "Для одного отчёта за указанную неделю либо последнего отчёта "
            "внутри периода выбирай latest_report. Перечисли в series_keys "
            "все и только запрошенные серии. Для структуры по уровням выбирай "
            "уровни без общей суммы. Для остальных типов и unsupported передавай []. "
            "Единый итог за несколько отчётных недель требует другого расчёта."
        )                
    prompt = json.dumps(
        {
            "module": catalog.module,
            "metrics": cards,
            "period_start": period.start.isoformat(),
            "period_end": period.end.isoformat(),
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
    raw_series = result.get("series_keys", [])
    if not isinstance(raw_series, list) or any(not isinstance(key, str) for key in raw_series):
        raise ValueError("Invalid report series keys")

    if isinstance(metric, ReportSeries):
        if shape not in ("report_series", "latest_report") or not raw_series:
            return None
        if len(set(raw_series)) != len(raw_series):
            return None
        if any(key not in metric.series for key in raw_series):
            return None
    elif raw_series or shape in ("report_series", "latest_report"):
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
        filter_value=filter_value,
        top_n=top_n,
        series_keys=tuple(raw_series),        
    )
    if await _verify_plan(question, today, catalog, metric, plan, resolved_filters):
        return plan
    return None