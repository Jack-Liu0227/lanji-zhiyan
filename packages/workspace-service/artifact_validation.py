"""Versioned, file-local artifact validation without domain-specific workflow rules."""
from __future__ import annotations

import copy
import csv_text as csv
import io
import json
import math
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

import artifact_quality

VISIBILITIES = frozenset(("reader", "supporting", "internal"))
_MEDIA_TYPES = {"text/markdown": ".md", "text/plain": ".txt", "text/csv": ".csv",
                "application/json": ".json", "application/x-bibtex": ".bib", "text/bibliography": ".bib"}
_VALIDATORS = {"json_schema": {"application/json"}, "text": {"text/markdown", "text/plain"},
               "csv": {"text/csv"}, "bibtex": {"application/x-bibtex", "text/bibliography"}}
_SCHEMA_KEYS = {"type", "enum", "required", "properties", "additionalProperties", "items", "minItems", "minLength",
                "$schema", "title", "description", "default", "examples"}


def _json_value(value: Any) -> bool:
    if value is None or type(value) in (str, bool, int):
        return True
    if type(value) is float:
        return math.isfinite(value)
    if isinstance(value, list):
        return all(_json_value(item) for item in value)
    return isinstance(value, dict) and all(isinstance(key, str) and _json_value(item) for key, item in value.items())


def schema(value: Any) -> None:
    """Check the same small schema vocabulary as task delivery, strictly.

    Unsupported keywords never become annotations by accident. No remote schema
    resolution, arbitrary code or optional third-party validator is involved.
    """
    if not isinstance(value, dict) or set(value) - _SCHEMA_KEYS:
        raise ValueError("JSON 产物约定包含当前不支持的校验规则")
    if "type" in value and value["type"] not in ("object", "array", "string", "number", "integer", "boolean", "null"):
        raise ValueError("JSON 产物约定类型无效")
    for key in ("minItems", "minLength"):
        if key in value and (type(value[key]) is not int or value[key] < 0):
            raise ValueError("JSON " + key + " 必须是非负整数")
    if "required" in value:
        required = value["required"]
        if (not isinstance(required, list) or any(not isinstance(key, str) for key in required)
                or len(required) != len(set(required))):
            raise ValueError("JSON required 必须是不重复字段名数组")
    if "properties" in value:
        properties = value["properties"]
        if not isinstance(properties, dict) or any(not isinstance(key, str) for key in properties):
            raise ValueError("JSON properties 必须是字段名到规则的对象")
        for rule in properties.values():
            schema(rule)
    if "additionalProperties" in value and type(value["additionalProperties"]) is not bool:
        raise ValueError("JSON additionalProperties 须为布尔值")
    if "items" in value:
        schema(value["items"])
    if "enum" in value:
        options = value["enum"]
        if not isinstance(options, list) or not options or not _json_value(options):
            raise ValueError("JSON enum 必须是非空 JSON 数组")
    for key in ("$schema", "title", "description"):
        if key in value and not isinstance(value[key], str):
            raise ValueError("JSON " + key + " 必须是文本")
    if "default" in value and not _json_value(value["default"]):
        raise ValueError("JSON default 必须是 JSON 值")
    if "examples" in value and (not isinstance(value["examples"], list) or not _json_value(value["examples"])):
        raise ValueError("JSON examples 必须是 JSON 数组")


def relative_path(value: Any) -> str:
    """Return an unambiguous project-local path safe on Windows and POSIX."""
    if not isinstance(value, str):
        raise ValueError("每个产物都需要项目内普通相对路径")
    normalized = value.replace("\\", "/")
    parts = normalized.split("/")
    if (not normalized or len(normalized) > 255 or normalized.startswith("/") or PureWindowsPath(value).drive or
            any(part in ("", ".", "..") or part.startswith(".") or part != part.strip() or part.endswith(".") for part in parts) or
            any(char in normalized for char in '<>:"|?*') or any(ord(char) < 32 for char in normalized)):
        raise ValueError("每个产物都需要项目内普通相对路径")
    reserved = {"con", "prn", "aux", "nul", *("com" + str(i) for i in range(1, 10)), *("lpt" + str(i) for i in range(1, 10))}
    if any(part.split(".", 1)[0].casefold() in reserved for part in parts):
        raise ValueError("产物相对路径不能使用 Windows 保留名称")
    return normalized


def binding(raw: Any, *, all_nodes: bool = False) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("产物定义必须是 JSON 对象")
    allowed = {"artifact_id", "relative", "path", "required_file", "media_type", "schema_version", "artifact_type",
               "visibility", "schema", "file_rules", "validators", "consumers", "purpose", "producer_node_id", "consumer_node_ids"}
    if set(raw) - allowed:
        raise ValueError("产物定义包含不支持的配置")
    paths = [relative_path(raw[key]) for key in ("relative", "path", "required_file") if key in raw]
    if not paths or len(set(paths)) != 1:
        raise ValueError("每个产物都需要唯一一致的项目内相对路径")
    relative = paths[0]
    identity = raw.get("artifact_id")
    if not isinstance(identity, str) or not identity.strip() or len(identity) > 120:
        raise ValueError("每个产物都需要有效的 artifact_id")
    identity = identity.strip()
    media_type = raw.get("media_type")
    if not isinstance(media_type, str) or media_type not in _MEDIA_TYPES or PurePosixPath(relative).suffix.lower() != _MEDIA_TYPES[media_type]:
        raise ValueError("产物 media_type 必须与已声明的文件格式一致：" + relative)
    visibility = raw.get("visibility", "internal")
    if not isinstance(visibility, str) or visibility not in VISIBILITIES:
        raise ValueError("产物可见范围必须为 reader、supporting 或 internal")
    schema_version = raw.get("schema_version", 1)
    if type(schema_version) is not int or schema_version < 1:
        raise ValueError("产物 schema_version 必须是正整数")
    artifact_type = raw.get("artifact_type", media_type)
    if not isinstance(artifact_type, str) or not artifact_type.strip() or len(artifact_type) > 120:
        raise ValueError("产物类型必须是非空文本")
    file_rules = raw.get("file_rules", {})
    if not isinstance(file_rules, dict) or set(file_rules) - {relative}:
        raise ValueError("file_rules 必须且只能指向当前产物路径")
    artifact_quality.validate_rules({"required_files": [relative], "file_rules": file_rules})
    if "require_candidate_match" in file_rules.get(relative, {}):
        raise ValueError("产物文件本地校验不支持跨文件 require_candidate_match")
    declared_schema = raw.get("schema")
    if "schema" in raw:
        if media_type != "application/json":
            raise ValueError("schema 仅适用于 JSON 产物")
        schema(declared_schema)
    validators = raw.get("validators", [])
    if not isinstance(validators, list) or len(validators) > 30:
        raise ValueError("产物校验器必须是有限数组")
    cleaned_validators = []
    names = set()
    for validator in validators:
        if not isinstance(validator, dict) or set(validator) - {"id", "version", "config"}:
            raise ValueError("校验器只能包含 id、version 和 config")
        name, version = validator.get("id"), validator.get("version", 1)
        config = validator.get("config", {})
        if (not isinstance(name, str) or name not in _VALIDATORS or name in names or
                type(version) is not int or version != 1 or not isinstance(config, dict)):
            raise ValueError("未注册、重复或不支持版本的产物校验器")
        if media_type not in _VALIDATORS[name]:
            raise ValueError("校验器与产物 media_type 不一致")
        if name == "json_schema":
            if declared_schema is None or config:
                raise ValueError("JSON 校验器使用产物声明的 schema，不能另写规则")
        elif config or relative not in file_rules:
            raise ValueError("text/csv/bibtex 校验器使用 file_rules，不能另写参数")
        cleaned_validators.append({"id": name, "version": version, "config": {}})
        names.add(name)
    consumers = raw.get("consumers", [])
    if not isinstance(consumers, list) or len(consumers) > 100:
        raise ValueError("产物消费者必须是有限数组")
    clean_consumers = []
    seen_consumers = set()
    for consumer in consumers:
        if not isinstance(consumer, dict) or set(consumer) - {"node_id", "port"}:
            raise ValueError("消费者只能包含 node_id 和 port")
        node_id, port = consumer.get("node_id"), consumer.get("port", "")
        if (not isinstance(node_id, str) or not node_id.strip() or len(node_id) > 80 or
                not isinstance(port, str) or port != port.strip() or len(port) > 120):
            raise ValueError("消费者节点和端口无效")
        if node_id in seen_consumers:
            raise ValueError("同一产物消费者节点不能重复")
        seen_consumers.add(node_id)
        clean_consumers.append({"node_id": node_id, "port": port})
    if "consumer_node_ids" in raw and raw["consumer_node_ids"] != [item["node_id"] for item in clean_consumers]:
        raise ValueError("consumer_node_ids 必须与 consumers 一致")
    purpose = raw.get("purpose", "")
    if not isinstance(purpose, str) or len(purpose) > 4000:
        raise ValueError("产物说明必须是有限文本")
    result = {"artifact_id": identity, "relative": relative, "media_type": media_type,
              "schema_version": schema_version, "artifact_type": artifact_type.strip(), "visibility": visibility,
              "validators": cleaned_validators, "consumers": clean_consumers, "purpose": purpose}
    if declared_schema is not None:
        result["schema"] = copy.deepcopy(declared_schema)
    if "producer_node_id" in raw:
        producer = raw["producer_node_id"]
        if not isinstance(producer, str) or not producer.strip() or len(producer) > 80:
            raise ValueError("producer_node_id 必须是节点 ID")
        result["producer_node_id"] = producer
    if file_rules:
        result["file_rules"] = copy.deepcopy(file_rules)
    if all_nodes:
        result["consumer_node_ids"] = [item["node_id"] for item in clean_consumers]
    return result


def _equal_json(left: Any, right: Any) -> bool:
    # JSON distinguishes booleans from numbers, unlike Python equality.
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_equal_json(left[key], right[key]) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_equal_json(a, b) for a, b in zip(left, right))
    return left == right


def _validate_json(value: Any, rule: dict, path: str = "$") -> None:
    kind = rule.get("type")
    types = {"object": dict, "array": list, "string": str, "number": (int, float), "boolean": bool, "null": type(None)}
    if kind == "integer":
        valid = type(value) in (int, float) and (type(value) is int or value.is_integer())
    else:
        valid = kind is None or isinstance(value, types[kind]) and not (kind == "number" and isinstance(value, bool))
    if not valid:
        raise ValueError("JSON 产物类型不符：" + path)
    if "enum" in rule and not any(_equal_json(value, option) for option in rule["enum"]):
        raise ValueError("JSON 产物取值不符：" + path)
    if isinstance(value, dict):
        for key in rule.get("required", []):
            if key not in value:
                raise ValueError("JSON 产物缺少字段：" + path + "." + key)
        properties = rule.get("properties", {})
        for key, child in properties.items():
            if key in value:
                _validate_json(value[key], child, path + "." + key)
        if rule.get("additionalProperties") is False and set(value) - set(properties):
            raise ValueError("JSON 产物包含未约定字段：" + path)
    if isinstance(value, list):
        if len(value) < rule.get("minItems", 0):
            raise ValueError("JSON 产物条目不足：" + path)
        if "items" in rule:
            for index, item in enumerate(value):
                _validate_json(item, rule["items"], path + "[" + str(index) + "]")
    if isinstance(value, str) and len(value) < rule.get("minLength", 0):
        raise ValueError("JSON 产物字段过短：" + path)


def _load_json(content: str) -> Any:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("JSON 字段重复：" + key)
            result[key] = value
        return result
    def constant(value):
        raise ValueError("JSON 不能包含非有限数值：" + value)
    value = json.loads(content.lstrip("﻿"), object_pairs_hook=pairs, parse_constant=constant)
    if not _json_value(value):
        raise ValueError("JSON 不能包含非有限数值")
    return value


def _validate_rules(relative: str, content: str, rules: dict) -> None:
    if PurePosixPath(relative).suffix.lower() != ".csv":
        artifact_quality.validate(relative, content, rules)
        return
    # The legacy artifact_quality CSV validator has filename-driven domain
    # conventions. Explicit orchestration contracts must not inherit those.
    if sum(not char.isspace() for char in content) < rules.get("min_chars", 0):
        raise ValueError(relative + ": min_chars 未满足")
    try:
        rows = [row for row in csv.reader(io.StringIO(content.lstrip("﻿"), newline=""), strict=True)
                if any(cell.strip() for cell in row)]
    except csv.Error as exc:
        raise ValueError(relative + ": CSV 格式无效") from exc
    if not rows or any(len(row) != len(rows[0]) for row in rows):
        raise ValueError(relative + ": CSV 必须有表头且字段数一致")
    headers = [value.strip() for value in rows[0]]
    if not all(headers) or len(set(headers)) != len(headers):
        raise ValueError(relative + ": CSV 表头不能为空或重复")
    if any(column not in headers for column in rules.get("required_columns", [])):
        raise ValueError(relative + ": CSV 缺少 required_columns")
    if len(rows) - 1 < rules.get("min_rows", 0):
        raise ValueError(relative + ": CSV min_rows 未满足")


def validate(relative: str, content: str, rules: dict, contracts: list[dict] | None = None) -> None:
    artifact_quality.validate_rules({"required_files": [relative], "file_rules": {relative: rules}
                                     if isinstance(rules, dict) else rules})
    matching = [binding(item) for item in contracts or [] if item.get("relative") == relative]
    if not matching:
        # Keep the existing non-orchestration validation path unchanged.
        artifact_quality.validate(relative, content, rules)
        return
    if len(matching) != 1:
        raise ValueError("同一文件只能绑定一个产物：" + relative)
    item = matching[0]
    own_rules = item.get("file_rules", {}).get(relative, {})
    if any(key in rules and rules[key] != value for key, value in own_rules.items()):
        raise ValueError("产物与调用方的校验规则不一致：" + relative)
    combined = {**own_rules, **rules}
    _validate_rules(relative, content, combined)
    if item["media_type"] == "application/json":
        try:
            value = _load_json(content)
        except (ValueError, TypeError) as exc:
            raise ValueError(relative + ": 不是有效的 JSON：" + str(exc)) from exc
        if "schema" in item:
            _validate_json(value, item["schema"])
