from pathlib import Path
from typing import Annotated, Literal, Self
import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator
from yaml.constructor import ConstructorError


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Key = Annotated[str, StringConstraints(pattern=r"^[a-z_][a-z0-9_]*$")]


class CatalogError(ValueError):
    pass


class CatalogLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            seen = set()
            for key_node, _ in node.value:
                key = self.construct_object(key_node)
                if not isinstance(key, str) or key in seen:
                    raise ConstructorError(None, None, f"Invalid or duplicate key: {key!r}", key_node.start_mark)
                seen.add(key)
        return super().construct_mapping(node, deep=deep)


class Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Dataset(Spec):
    schema_name: Text = Field(alias="schema")
    table: Text
    time_column: Text | None = None


class Column(Spec):
    column: Text
    label: Text


class MeasureOption(Column):
    description: Text | None = None    


class DictionaryDimension(Column):
    dictionary: Text
    display_labels: dict[Text, Text] = Field(default_factory=dict)


class ColumnDimension(Spec):
    label: Text
    dictionary: Text
    columns: dict[Text, Column] = Field(min_length=1)    
    

class MetricSpec(Spec):
    id: Key
    name: Text
    dataset: Key
    description: Text
    synonyms: list[Text] = Field(default_factory=list)


class MetricBase(MetricSpec):
    period_label: Text


class CurrentCategoryValues(MetricSpec):
    calculation: Literal["current_category_values"]
    category: Column
    value: Column


class MonthlyCount(MetricBase):
    calculation: Literal["monthly_count"]
    filters: dict[Text, str] = Field(default_factory=dict)
    group_by: list[Column] = Field(default_factory=list)
    value_label: Text


class LatestSnapshot(MetricBase):
    calculation: Literal["latest_snapshot_per_month"]
    columns: list[Column] = Field(min_length=1)


class NumericAggregate(MetricBase):
    calculation: Literal["numeric_aggregate"]
    operation: Literal["sum", "avg"]
    measure: Column
    dimension: Key


class SelectableAggregate(MetricBase):
    calculation: Literal["selectable_aggregate"]
    operation: Literal["sum", "avg"]
    dimension: Key
    measures: dict[Key, MeasureOption] = Field(min_length=1)
    daily_label: Text | None = None    


class ColumnDimensionAggregate(MetricBase):
    calculation: Literal["column_dimension_aggregate"]
    operation: Literal["sum", "avg"]
    dimension: Key
    filter_column: Text
    filter_label: Text
    value_label: Text


class RankedSum(MetricBase):
    calculation: Literal["ranked_sum"]
    group: Column
    measure: Column


class ReportSeriesColumn(Column):
    filters: dict[Text, str] = Field(default_factory=dict)
    role: Literal["total", "part"] | None = None


class ReportExactFilter(Column):
    kind: Literal["hostname"]
    

class ReportSeries(MetricBase):
    calculation: Literal["report_series"]
    series: dict[Key, ReportSeriesColumn] = Field(min_length=1)
    exact_filter: ReportExactFilter | None = None


class LabeledPeriodSeries(MetricBase):
    calculation: Literal["labeled_period_series"]
    axis_column: Text
    axes: dict[Literal["week", "month", "year"], Text] = Field(min_length=1)
    dimensions: list[Column] = Field(default_factory=list)
    series: dict[Key, Column] = Field(min_length=1)
    point_operation: Literal["direct", "sum", "single_non_null"]


class SnapshotLookup(MetricBase):
    calculation: Literal["snapshot_lookup"]
    entity: Column
    dimensions: list[Column] = Field(default_factory=list)
    value: Column
    lower_is_better: bool | None = None
    include_period: bool = True


class LatestSnapshotShares(MetricBase):
    calculation: Literal["latest_snapshot_shares"]
    columns: list[Column] = Field(min_length=2)


class PeriodEndSnapshot(MetricBase):
    calculation: Literal["period_end_snapshot"]
    series: dict[Key, Column] = Field(min_length=1)    


class LatestEntityDistribution(MetricBase):
    calculation: Literal["latest_entity_distribution"]
    entity_column: Text
    category: Column
    value_label: Text


Metric = Annotated[
    MonthlyCount | LatestSnapshot | NumericAggregate | SelectableAggregate | ColumnDimensionAggregate | RankedSum | ReportSeries | LatestSnapshotShares | PeriodEndSnapshot | LabeledPeriodSeries | CurrentCategoryValues | LatestEntityDistribution | SnapshotLookup, 
    Field(discriminator="calculation"),
]


class Catalog(Spec):
    module: Text
    datasets: dict[Key, Dataset]
    dimensions: dict[Key, DictionaryDimension] = Field(default_factory=dict)
    column_dimensions: dict[Key, ColumnDimension] = Field(default_factory=dict)     
    metrics: list[Metric] = Field(min_length=1)

    @model_validator(mode="after")
    def check_metrics(self) -> Self:
        seen = set()
        for metric in self.metrics:
            if metric.id in seen:
                raise ValueError(f"Duplicate metric id: {metric.id}")
            seen.add(metric.id)
            if metric.dataset not in self.datasets:
                raise ValueError(f"{metric.id}: unknown dataset {metric.dataset}")
            dataset = self.datasets[metric.dataset]
            if isinstance(metric, CurrentCategoryValues):
                if metric.category.column == metric.value.column:
                    raise ValueError(f"{metric.id}: category and value use the same column")
                labels = [metric.category.label, metric.value.label]
            else:
                if dataset.time_column is None:
                    raise ValueError(f"{metric.id}: dataset requires a time column")
                labels = [metric.period_label]

            if isinstance(metric, MonthlyCount):
                labels.extend(item.label for item in metric.group_by)
                labels.append(metric.value_label)
            elif isinstance(metric, (NumericAggregate, SelectableAggregate)):
                if metric.dimension not in self.dimensions:
                    raise ValueError(f"{metric.id}: unknown dimension {metric.dimension}")
                labels.append(self.dimensions[metric.dimension].label)
                if isinstance(metric, SelectableAggregate) and metric.daily_label is not None:
                    labels.append(metric.daily_label)                
                measures = (
                    [metric.measure]
                    if isinstance(metric, NumericAggregate)
                    else metric.measures.values()
                )
                for measure in measures:
                    if (
                        measure.label in labels
                        or len(measure.label.encode("utf-8")) > 63
                        or "\x00" in measure.label
                    ):
                        raise ValueError(f"{metric.id}: invalid measure label {measure.label!r}")
            elif isinstance(metric, ColumnDimensionAggregate):
                if metric.dimension not in self.column_dimensions:
                    raise ValueError(f"{metric.id}: unknown column dimension {metric.dimension}")

                dimension = self.column_dimensions[metric.dimension]
                output_labels = [item.label for item in dimension.columns.values()]
                if metric.period_label in output_labels or len(output_labels) != len(set(output_labels)):
                    raise ValueError(f"{metric.id}: duplicate series label")

                physical = [item.column for item in dimension.columns.values()]
                if len(physical) != len(set(physical)):
                    raise ValueError(f"{metric.id}: duplicate dimension column")

                labels.append(metric.value_label)
                for label in output_labels:
                    if len(label.encode("utf-8")) > 63 or "\x00" in label:
                        raise ValueError(f"{metric.id}: invalid series label {label!r}") 
            elif isinstance(metric, RankedSum):
                labels = [metric.group.label, metric.measure.label]
            elif isinstance(metric, PeriodEndSnapshot):
                labels.extend(["Год", "Квартал"])
                labels.extend(item.label for item in metric.series.values())
                physical = [item.column for item in metric.series.values()]
                if len(physical) != len(set(physical)):
                    raise ValueError(f"{metric.id}: duplicate snapshot column")
            elif isinstance(metric, LabeledPeriodSeries):
                axis_values = list(metric.axes.values())
                if len(axis_values) != len(set(axis_values)):
                    raise ValueError(f"{metric.id}: duplicate period axis label")

                dataset = self.datasets[metric.dataset]
                physical = [
                    dataset.time_column,
                    metric.axis_column,
                    *(item.column for item in metric.dimensions),
                    *(item.column for item in metric.series.values()),
                ]
                if len(physical) != len(set(physical)):
                    raise ValueError(f"{metric.id}: overlapping period or data columns")

                labels.extend(item.label for item in metric.dimensions)
                labels.extend(item.label for item in metric.series.values())                
            elif isinstance(metric, ReportSeries):
                labels.extend(item.label for item in metric.series.values())
                roles = [item.role for item in metric.series.values()]
                if any(role is not None for role in roles):
                    if None in roles or roles.count("total") != 1 or "part" not in roles:
                        raise ValueError(
                            f"{metric.id}: expected one total and a role for every breakdown series"
                        )
            elif isinstance(metric, SnapshotLookup):
                columns = [metric.entity, *metric.dimensions, metric.value]
                physical = [dataset.time_column, *(item.column for item in columns)]
                if len(physical) != len(set(physical)):
                    raise ValueError(f"{metric.id}: duplicate snapshot lookup column")
                labels.extend(item.label for item in columns)                
            elif isinstance(metric, LatestSnapshotShares):
                labels = [item.label for item in metric.columns]
                physical = [item.column for item in metric.columns]
                if len(physical) != len(set(physical)):
                    raise ValueError(f"{metric.id}: duplicate share column")                
            elif isinstance(metric, LatestEntityDistribution):
                labels.extend([metric.category.label, metric.value_label])
            elif isinstance(metric, LatestSnapshot):
                labels.extend(item.label for item in metric.columns)
            if len(labels) != len(set(labels)):
                raise ValueError(f"{metric.id}: duplicate output label")
            if any(len(label.encode("utf-8")) > 63 or "\x00" in label for label in labels):
                raise ValueError(f"{metric.id}: invalid PostgreSQL output label")
        return self


def load_catalog(path: Path) -> Catalog:
    try:
        raw = yaml.load(path.read_text(encoding="utf-8"), Loader=CatalogLoader)
        return Catalog.model_validate(raw)
    except (OSError, UnicodeError, yaml.YAMLError, ValidationError) as exc:
        raise CatalogError(f"{path}: {exc}") from exc


def load_catalogs(directory: Path) -> dict[str, Catalog]:
    by_module = {}
    sources = {}
    for path in sorted(directory.glob("*")):
        if not path.is_file() or path.suffix.lower() not in {".yaml", ".yml"}:
            continue
        catalog = load_catalog(path)
        if catalog.module in sources:
            raise CatalogError(f"Duplicate module {catalog.module!r}: {sources[catalog.module]} and {path}")
        by_module[catalog.module] = catalog
        sources[catalog.module] = path
    return by_module
