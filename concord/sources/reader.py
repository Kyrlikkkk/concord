from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID

from .adapters import sqlalchemy
from .relations import projection_queries


def type_family(sql_type):
    try:
        native = sql_type.python_type
    except (AttributeError, NotImplementedError):
        return None
    families = {str: "text", int: "number", float: "number", Decimal: "number",
                bool: "boolean", date: "date", time: "time", datetime: "datetime", UUID: "uuid"}
    return families.get(native)


def catalog(conn, schema, table_names=None):
    inspector = sqlalchemy().inspect(conn)
    schemas = inspector.get_schema_names()
    if schema is None:
        return {"schemas": schemas}
    if schema not in schemas:
        raise ValueError(f"Схема не найдена: {schema}")
    columns = inspector.get_multi_columns(schema=schema, filter_names=table_names)
    primary = inspector.get_multi_pk_constraint(schema=schema, filter_names=table_names)
    options = {"postgresql_ignore_search_path": True} if conn.dialect.name == "postgresql" else {}
    foreign = inspector.get_multi_foreign_keys(schema=schema, filter_names=table_names, **options)
    tables = []
    for key, fields in sorted(columns.items()):
        tables.append({
            "table": key[1],
            "columns": [{"name": c["name"], "type": str(c["type"]), "nullable": c["nullable"],
                         "family": type_family(c["type"])}
                        for c in fields],
            "primary_key": primary[key]["constrained_columns"],
            "foreign_keys": [
                dict(name=fk["name"], columns=fk["constrained_columns"],
                     target_schema=fk["referred_schema"] or schema, target_table=fk["referred_table"],
                     target_columns=fk["referred_columns"]) for fk in foreign[key]
            ],
        })
    return {"schema": schema, "tables": tables}


def _queries(conn, profile, id_path, field_paths):
    if not profile.table or not profile.schema:
        raise ValueError("Для запуска укажите schema и table в профиле источника")
    names = None if profile.routes or profile.relations else [profile.table]
    schema = catalog(conn, profile.schema, table_names=names)
    tables = {t["table"]: t for t in schema["tables"]}
    return projection_queries(profile, tables, id_path, field_paths)


def projection(conn, profile, id_path, field_paths):
    for paths, query in _queries(conn, profile, id_path, field_paths):
        with conn.execute(query.execution_options(yield_per=1000)) as result:
            for row in result:
                key = row[0]
                if isinstance(key, UUID):
                    key = str(key)
                if type(key) not in (str, int):
                    raise ValueError(f"Ожидался целочисленный, строковый или UUID идентификатор в {id_path}")
                yield {id_path: key, **{path: feature(v, path) for path, v in zip(paths, row[1:])}}


def projection_count(conn, profile, id_path, field_paths):
    """Count projected rows without transferring their values to the client."""
    sa = sqlalchemy()
    total = 0
    for _, query in _queries(conn, profile, id_path, field_paths):
        count_query = sa.select(sa.func.count()).select_from(query.order_by(None).subquery())
        total += conn.execute(count_query).scalar_one()
    return total


PREVIEW_IDS = 5
PREVIEW_VALUES = 5


def preview_relation(conn, profile, tables, relation, id_column, column):
    """Тот же переход, что при запуске. Ограничиваем примеры отдельно для каждого ID."""
    sa = sqlalchemy()
    target = relation["to_table"]
    info = next((c for c in tables[target]["columns"] if c["name"] == column), None)
    if not info or not info["family"] or column in relation["to"]:
        raise ValueError("Выберите поле со значениями, отличное от колонок связи")
    path = "__preview__"
    step = {"table": target, "from": relation["from"], "to": relation["to"]}
    sample = replace(profile, routes={path: {"via": [step], "column": column}})
    id_path = f"{profile.schema}.{profile.table}.{id_column}"
    (_, base), (_, joined) = projection_queries(sample, tables, id_path, [path])
    key, value = joined.selected_columns
    ids = conn.execute(base.distinct().order_by(key).limit(PREVIEW_IDS)).scalars().all()
    if any(type(key) not in (int, str, UUID) or not str(key).strip() for key in ids):
        raise ValueError("Выберите непустой строковый, целочисленный или UUID идентификатор")
    rows = {key: {"id": str(key) if isinstance(key, UUID) else key, "count": 0, "values": []}
            for key in ids}
    if not ids:
        return []
    if info["family"] == "text":
        if conn.dialect.name == "postgresql":
            value = sa.cast(value, sa.String)
        value = sa.func.substr(value, 1, 161)
    ranked = joined.where(key.in_(ids)).with_only_columns(
        key.label("entity_id"), value.label("example"),
        sa.func.count().over(partition_by=key).label("total"),
        sa.func.row_number().over(partition_by=key, order_by=(value.is_(None), value)).label("pos")
    ).subquery()
    query = sa.select(ranked).where(ranked.c.pos <= PREVIEW_VALUES).order_by(ranked.c.pos)
    for key, value, count, _ in conn.execute(query):
        row = rows[key]
        row["count"] = count
        raw = feature(value, column)
        row["values"].append(raw[:160] + "…" if raw and len(raw) > 160 else raw)
    return list(rows.values())


def feature(value, path):
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, (int, float, Decimal, UUID, timedelta)):
        return str(value)
    raise ValueError(f"Для {path} требуется скалярный текстовый, числовой или календарный признак")
