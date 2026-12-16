"""Построение запросов по подтверждённым внешним ключам в одной схеме."""
from collections import defaultdict
from dataclasses import dataclass
import re

from .adapters import sqlalchemy


@dataclass(frozen=True)
class Hop:
    table: str
    source_columns: tuple[str, ...]
    target_columns: tuple[str, ...]


def role_label(source_columns):
    """Derive a readable route role from the root-side join columns."""
    names = [re.sub(r"(?:_id|_key)$", "", column, flags=re.IGNORECASE).replace("_", " ").strip()
             for column in source_columns]
    if not names:
        return None
    if all(name.casefold() in {"id", "pk", "key", "uuid"} for name in names):
        return None
    if len(names) == 1:
        common = {"buyer": "Покупатель", "seller": "Продавец"}
        if names[0].casefold() in common:
            return common[names[0].casefold()]
    return "Роль · " + " / ".join(names)


def declared_edges(schema, tables):
    edges = defaultdict(set)
    for child, table in tables.items():
        for fk in table["foreign_keys"]:
            parent = fk["target_table"]
            if fk["target_schema"] != schema or parent not in tables:
                continue
            source, target = tuple(fk["columns"]), tuple(fk["target_columns"])
            edges[child].add(Hop(parent, source, target))
            edges[parent].add(Hop(child, target, source))
    return edges


def validate_route_spec(spec):
    if (not isinstance(spec, dict) or set(spec) not in ({"via", "column"}, {"via", "column", "label"})
            or ("label" in spec and (not isinstance(spec["label"], str) or not spec["label"].strip()))):
        raise ValueError("Связанному полю нужны via и column")
    if not isinstance(spec["via"], list) or not spec["via"]:
        raise ValueError("via должен содержать переходы между таблицами")
    if not isinstance(spec["column"], str) or not spec["column"].strip():
        raise ValueError("Имя колонки связанного поля должно быть непустой строкой")
    for step in spec["via"]:
        if not isinstance(step, dict) or set(step) != {"table", "from", "to"}:
            raise ValueError("Переходу нужны table, from и to")
        if not isinstance(step["table"], str) or not step["table"].strip():
            raise ValueError("Имя таблицы перехода должно быть непустой строкой")
        for key in ("from", "to"):
            columns = step[key]
            if (not isinstance(columns, list) or not columns
                    or not all(isinstance(column, str) and column.strip() for column in columns)):
                raise ValueError(f"Колонки {key} нужно перечислить непустым списком имён")
            if len(set(columns)) != len(columns):
                raise ValueError(f"В списке колонок {key} есть повторения")
        if len(step["from"]) != len(step["to"]):
            raise ValueError("Для составной связи число колонок from и to должно совпадать")


def validate_route_specs(routes):
    if not isinstance(routes, dict):
        raise ValueError("routes должен описывать пути связанных полей")
    for path, spec in routes.items():
        if not isinstance(path, str) or not path.strip():
            raise ValueError("Имя связанного поля должно быть непустой строкой")
        validate_route_spec(spec)


def validate_relation_specs(relations):
    if not isinstance(relations, list):
        raise ValueError("relations должен быть списком подтверждённых связей")
    required = {"from_table", "from", "to_table", "to"}
    for relation in relations:
        if not isinstance(relation, dict) or set(relation) != required:
            raise ValueError("Связи нужны from_table, from, to_table и to")
        for key in ("from_table", "to_table"):
            if not isinstance(relation[key], str) or not relation[key].strip():
                raise ValueError(f"{key} должен быть непустым именем таблицы")
        for key in ("from", "to"):
            columns = relation[key]
            if (not isinstance(columns, list) or not columns
                    or not all(isinstance(column, str) and column.strip() for column in columns)):
                raise ValueError(f"Колонки {key} нужно перечислить непустым списком имён")
            if len(set(columns)) != len(columns):
                raise ValueError(f"В списке колонок {key} есть повторения")
        if len(relation["from"]) != len(relation["to"]):
            raise ValueError("Для составной связи число колонок from и to должно совпадать")


def available_edges(schema, tables, root, routes, relations):
    # Объявленные в БД внешние ключи и связи, явно сохранённые в профиле.
    edges = declared_edges(schema, tables)
    validate_route_specs(routes)
    validate_relation_specs(relations)

    for relation in relations:
        source_table, target_table = relation["from_table"], relation["to_table"]
        if source_table not in tables:
            raise ValueError(f"Связь профиля: таблица не найдена: {source_table}")
        if target_table not in tables:
            raise ValueError(f"Связь профиля: таблица не найдена: {target_table}")
        source_names = {column["name"] for column in tables[source_table]["columns"]}
        target_names = {column["name"] for column in tables[target_table]["columns"]}
        missing_source = [column for column in relation["from"] if column not in source_names]
        missing_target = [column for column in relation["to"] if column not in target_names]
        if missing_source:
            raise ValueError(f"Связь профиля: в таблице {source_table} нет колонки "
                             + ", ".join(missing_source))
        if missing_target:
            raise ValueError(f"Связь профиля: в таблице {target_table} нет колонки "
                             + ", ".join(missing_target))
        source_columns, target_columns = tuple(relation["from"]), tuple(relation["to"])
        edges[source_table].add(Hop(target_table, source_columns, target_columns))
        edges[target_table].add(Hop(source_table, target_columns, source_columns))

    if not routes:
        return edges
    if root not in tables:
        raise ValueError(f"Таблица не найдена: {root}")

    for path, spec in routes.items():
        current = root
        for number, step in enumerate(spec["via"], 1):
            target = step["table"]
            if current not in tables:
                raise ValueError(f"Маршрут {path}, переход {number}: таблица не найдена: {current}")
            if target not in tables:
                raise ValueError(f"Маршрут {path}, переход {number}: таблица не найдена: {target}")
            source_columns, target_columns = tuple(step["from"]), tuple(step["to"])
            source_names = {column["name"] for column in tables[current]["columns"]}
            target_names = {column["name"] for column in tables[target]["columns"]}
            missing_source = [column for column in source_columns if column not in source_names]
            missing_target = [column for column in target_columns if column not in target_names]
            if missing_source:
                raise ValueError(f"Маршрут {path}, переход {number}: в таблице {current} нет колонки "
                                 + ", ".join(missing_source))
            if missing_target:
                raise ValueError(f"Маршрут {path}, переход {number}: в таблице {target} нет колонки "
                                 + ", ".join(missing_target))
            hop = Hop(target, source_columns, target_columns)
            if current not in edges or hop not in edges[current]:
                raise ValueError(f"Связь {current} → {target} не объявлена во внешних ключах "
                                 "или в профиле источника")
            current = target

        if spec["column"] not in {column["name"] for column in tables[current]["columns"]}:
            raise ValueError(f"Маршрут {path}: в таблице {current} нет колонки {spec['column']}")
    return edges


def resolve_route(root, spec, tables, edges):
    validate_route_spec(spec)
    hops = []
    current = root
    for step in spec["via"]:
        hop = Hop(step["table"], tuple(step["from"]), tuple(step["to"]))
        if current not in edges or hop not in edges[current]:
            raise ValueError(f"Связь {current} → {hop.table} с указанными колонками не найдена")
        hops.append(hop)
        current = hop.table
    column = spec["column"]
    if column not in [c["name"] for c in tables[current]["columns"]]:
        raise ValueError(f"Колонка {column} не найдена в таблице {current}")
    return tuple(hops), column


def projection_queries(profile, tables, id_path, paths):
    sa = sqlalchemy()
    root = profile.table
    if root not in tables:
        raise ValueError(f"Таблица не найдена: {root}")

    def relation(name):
        fields = [sa.column(c["name"]) for c in tables[name]["columns"]]
        return sa.table(name, *fields, schema=profile.schema)

    base = relation(root).alias("root_entity")
    prefix = f"{profile.schema}.{root}."
    direct = {prefix + c.name: c.name for c in base.c}
    if id_path not in direct:
        raise ValueError(f"Не найден идентификатор {id_path} в таблице {root}")
    key = base.c[direct[id_path]]
    edges = available_edges(profile.schema, tables, root, profile.routes, profile.relations)
    groups = {(): []}  # Базовый запрос сохраняет ID, даже если связей нет.
    seen = set()
    for path in paths:
        if path in direct and path not in profile.routes:
            route, column = (), direct[path]
        elif path in profile.routes and path not in direct:
            route, column = resolve_route(root, profile.routes[path], tables, edges)
        else:
            raise ValueError(f"Не найден путь или имя неоднозначно: {path}")
        # Внешний ключ может просто копировать выбранный ID в другую таблицу.
        id_copies = {key.name}
        for hop in route:
            id_copies = {b for a, b in zip(hop.source_columns, hop.target_columns) if a in id_copies}
        if column in id_copies:
            raise ValueError(f"Поле {path} повторяет выбранный идентификатор")
        if (route, column) in seen:
            raise ValueError(f"Признак {path} повторяет уже выбранное поле")
        seen.add((route, column))
        groups.setdefault(route, []).append((path, column))

    for route, fields in groups.items():
        current = joins = base
        for i, hop in enumerate(route):
            target = relation(hop.table).alias(f"rel_{i}")
            condition = sa.and_(*(current.c[a] == target.c[b]
                                  for a, b in zip(hop.source_columns, hop.target_columns)))
            joins = joins.join(target, condition)
            current = target
        selection = [current.c[col] for _, col in fields]
        yield [path for path, _ in fields], sa.select(key, *selection).select_from(joins)
