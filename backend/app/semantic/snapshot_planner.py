import json
import re
from dataclasses import dataclass
from ..config import MAX_ROWS
from ..dates import Period
from ..db import run_internal_query
from ..llm_client import generate_structured
from .catalog import Catalog, Dataset, SnapshotLookup
from .compiler import SnapshotSelection, _ident, _in_period, _table


@dataclass(frozen=True)
class SnapshotDecision:
    metric: SnapshotLookup
    selection: SnapshotSelection
    top_n: int | None
    evidence: list[dict[str, str]]


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold().replace("ё", "е"))


async def _resolve(dataset: Dataset, period: Period, column: str, phrase: str) -> str | None:
    words = _words(phrase)
    if not words:
        return None

    table = _table(dataset)
    stamp = _ident(dataset.time_column)
    field = _ident(column)
    sql = (
        f"SELECT DISTINCT {field} AS value FROM {table} "
        f"WHERE {stamp} = (SELECT MAX({stamp}) FROM {table} WHERE {_in_period(stamp)}) "
        f"AND strpos(' ' || trim(regexp_replace(replace(lower({field}), 'ё', 'е'), "
        "'[^[:alnum:]]+', ' ', 'g')) || ' ', ' ' || $3::text || ' ') > 0 "
        "LIMIT 2"
    )
    rows = await run_internal_query(sql, period.start, period.end, " ".join(words))
    return rows[0]["value"] if len(rows) == 1 else None


async def plan_snapshot(
    question: str, period: Period, catalog: Catalog, metrics: list[SnapshotLookup]
) -> SnapshotDecision | None:
    by_id = {m.id: m for m in metrics}
    cards = []
    columns = set()
    for m in metrics:
        dims = [m.entity, *m.dimensions]
        columns.update(c.column for c in dims)
        cards.append({
            "id": m.id, "name": m.name, "description": m.description,
            "synonyms": m.synonyms, "value": m.value.label,
            "entity": m.entity.model_dump(),
            "dimensions": [c.model_dump() for c in m.dimensions],
            "row_grain": [c.label for c in dims],
            "lower_is_better": m.lower_is_better,
        })

    schema = {
        "type": "object",
        "properties": {
            "metric_id": {"enum": [*by_id, None]},
            "filters": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "column": {"enum": sorted(columns)},
                        "quote": {"type": "string"},
                        "name": {"type": "string"},
                    },
                    "required": ["column", "quote", "name"],
                    "additionalProperties": False,
                },
            },
            "ranking": {"enum": ["leaders", "laggards", None]},
            "top_n": {"type": ["integer", "null"]},
        },
        "required": ["metric_id", "filters", "ranking", "top_n"],
        "additionalProperties": False,
    }
    raw = await generate_structured(
        system=(
            "Выбери один показатель для чтения готовых значений на последнюю общую "
            "отчётную дату заданного года. Допустимы точные фильтры по перечисленным "
            "полям и топ N. Для каждого явно названного значения передай column, "
            "quote (дословный фрагмент вопроса) и name (то же собственное название "
            "в именительном падеже). Сохрани отличительные слова и числа; не добавляй "
            "неупомянутые уточнения. Общий термин типа объекта можно опустить. "
            "row_grain перечисляет поля, сочетание которых описывает одну строку "
            "на отчётную дату. Выбери карточку, которая даёт запрошенную "
            "детализацию после применения фильтров. Если свободное измерение "
            "добавит строки с подробностями, которых пользователь не просил, "
            "такая карточка не подходит. "
            "Различай разрез и фильтр: «у разных объектов», «по всем объектам» "
            "и «в разрезе объектов» оставляют поле свободным. Фильтр нужен "
            "для конкретного названного значения. Для обычной "
            "выборки ranking и top_n равны null. Для лидеров и отстающих нужны "
            "направление и явно указанное количество. Если нужен другой период, "
            "динамика, сравнение дат, агрегат или неподдержанный фильтр, верни "
            "metric_id=null."
        ),
        prompt=json.dumps({"question": question, "year": period.start.year,
                           "metrics": cards}, ensure_ascii=False),
        schema=schema,
    )
    answer = json.loads(raw)
    if not isinstance(answer, dict) or set(answer) != set(schema["required"]):
        return None
    metric_id = answer["metric_id"]
    if not isinstance(metric_id, str) or metric_id not in by_id:
        return None
    metric = by_id[metric_id]
    ranking, top_n = answer["ranking"], answer["top_n"]
    if ranking is None:
        if top_n is not None:
            return None
    elif (ranking not in ("leaders", "laggards") or metric.lower_is_better is None
          or type(top_n) is not int or not 1 <= top_n <= MAX_ROWS):
        return None

    dataset = catalog.datasets[metric.dataset]
    allowed = {c.column: c.label for c in [metric.entity, *metric.dimensions]}
    filters = {}
    evidence = []
    if not isinstance(answer["filters"], list):
        return None
    for item in answer["filters"]:
        if not isinstance(item, dict) or set(item) != {"column", "quote", "name"}:
            return None
        column, quote, name = (item[k] for k in ("column", "quote", "name"))
        if not all(isinstance(s, str) and s.strip() for s in (column, quote, name)):
            return None
        if column not in allowed or column in filters:
            return None
        if not re.search(r"(?<!\w)" + re.escape(quote) + r"(?!\w)", question, re.I):
            return None
        value = await _resolve(dataset, period, column, name)
        if value is None:
            return None
        filters[column] = value
        evidence.append({"field": allowed[column], "quote": quote,
                         "lookup": name, "value": value})

    if ranking and (metric.entity.column in filters
                    or any(c.column not in filters for c in metric.dimensions)):
        return None
    fields = [dataset.time_column] if metric.include_period else []
    fields.append(metric.entity.column)
    if not ranking:
        fields.extend(c.column for c in metric.dimensions)
    fields.append(metric.value.column)
    selection = SnapshotSelection(tuple(fields), tuple(filters.items()), ranking)
    return SnapshotDecision(metric, selection, top_n, evidence)
