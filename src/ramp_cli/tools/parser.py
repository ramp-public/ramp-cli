"""Parse OpenAPI operations exposed to the CLI into ToolDef structures."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

import jsonref

_AGENT_TOOLS_PREFIX = "/developer/v1/agent-tools/"
_HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete"})
_CLI_PLATFORM = "cli"


class ParamType(StrEnum):
    """Determines how a parameter is represented as a CLI flag.

    STRING/INT/BOOL  → simple Click option
    ENUM             → click.Choice with allowed values
    ENUM_ARRAY       → comma-separated string of allowed values
    ARRAY            → JSON string (simple items) or --json (complex items)
    OBJECT           → always requires --json escape hatch
    """

    STRING = "string"
    INT = "int"
    BOOL = "bool"
    ENUM = "enum"
    ENUM_ARRAY = "enum_array"
    ARRAY = "array"
    OBJECT = "object"
    FILE = "file"


# Maps OpenAPI type strings to ParamType for simple scalar properties.
_SIMPLE_TYPE_MAP: dict[str, ParamType] = {
    "string": ParamType.STRING,
    "integer": ParamType.INT,
    "number": ParamType.INT,
    "boolean": ParamType.BOOL,
}


@dataclass(slots=True)
class ToolParam:
    """A single parameter for an agent tool command."""

    name: str
    flag: str  # CLI flag name — matches the API property name (snake_case)
    description: str
    type: ParamType
    required: bool = False
    default: Any = None
    enum_values: list[str] | None = None
    is_complex: bool = False  # True when the param needs --json rather than a flag
    location: str = "body"  # path, query, body, or form


@dataclass(slots=True)
class JsonSchema:
    """Small schema model used to validate raw --json bodies."""

    properties: dict[str, JsonSchema] = field(default_factory=dict)
    required_properties: set[str] = field(default_factory=set)
    enum_values: list[str] | None = None
    array_item: JsonSchema | None = None
    additional_properties_allowed: bool = True
    nullable: bool = False


@dataclass(frozen=True, slots=True)
class PaginationSpec:
    """A single, schema-inferred continuation contract."""

    strategy: str
    response_path: tuple[str, ...]
    cursor_param: str
    cursor_location: str
    cursor_type: str


@dataclass(slots=True)
class ToolDef:
    """An agent tool parsed from the OpenAPI spec."""

    name: str  # kebab-case endpoint name, e.g. "get-funds"
    path: str  # full API path, e.g. "/developer/v1/agent-tools/get-funds"
    http_method: str
    summary: str  # one-line summary from OpenAPI
    description: str  # full description from the request body schema
    category: str = ""  # from the second tag in the spec (set by core)
    alias: str = ""  # human-friendly CLI name from x-alias (e.g. "list")
    operation_id: str = ""  # Join key for availability
    params: list[ToolParam] = field(default_factory=list)
    required_scopes: list[str] = field(default_factory=list)
    request_schema_name: str = ""
    response_schema_name: str = ""
    json_schema: JsonSchema | None = None
    request_content_type: str = "application/json"
    source: str = "agent-tools"
    pagination: PaginationSpec | None = None

    @property
    def display_name(self) -> str:
        """Human-friendly command name, e.g. 'transactions list'."""
        if self.category and self.alias:
            return f"{self.category} {self.alias}"
        return self.alias or self.name


def _extract_category(tags: list[str]) -> str:
    """Extract the CLI category from the final operation tag."""
    return tags[-1] if tags else ""


def _is_retired_operation(path: str, operation: dict) -> bool:
    """Keep the retired Agent Wallet surface out of bundled and refreshed specs.

    This is a CLI product decision, not an upstream availability flag. Match
    both the service namespace and tags so retagging a wallet endpoint or
    exposing a wallet tool through the agent-tools namespace cannot restore it.
    Agent Cards, funds, and standalone agent identities remain supported.
    """
    return (
        path == "/developer/v1/agent-wallet"
        or path.startswith("/developer/v1/agent-wallet/")
        or any(
            tag.casefold().replace("_", "-").replace(" ", "-") == "agent-wallet"
            for tag in operation.get("tags", [])
        )
    )


def _operation_name(
    path: str,
    method: str,
    method_def: dict,
    *,
    shared_path: bool = False,
) -> str:
    """Return a stable internal name while preserving legacy tool identities."""
    if path.startswith(_AGENT_TOOLS_PREFIX):
        endpoint_name = path.rsplit("/", 1)[-1]
        return f"{method}-{endpoint_name}" if shared_path else endpoint_name
    return method_def.get("operationId") or path.rsplit("/", 1)[-1]


def parse_spec(
    spec_path: Path,
    *,
    source: str = "agent-tools",
    category: str = "",
    path_prefix: str | None = None,
    require_alias: bool = False,
    alias_as_name: bool = False,
    synthesize_cli_tools: bool = True,
) -> list[ToolDef]:
    """Parse selected OpenAPI operations into sorted ToolDefs."""
    with open(spec_path) as f:
        return parse_spec_dict(
            json.load(f),
            source=source,
            category=category,
            path_prefix=path_prefix,
            require_alias=require_alias,
            alias_as_name=alias_as_name,
            synthesize_cli_tools=synthesize_cli_tools,
        )


def load_component_schema(spec_path: Path, schema_name: str) -> dict[str, Any]:
    """Load a fully dereferenced component schema from an OpenAPI document."""
    with open(spec_path) as f:
        spec = jsonref.replace_refs(json.load(f), proxies=False)

    schemas = spec.get("components", {}).get("schemas", {})
    if "+" in schema_name:
        return _flatten_object_schema(
            {
                "allOf": [
                    {"$ref": f"#/components/schemas/{name}"}
                    for name in schema_name.split("+")
                ]
            },
            schemas,
        )
    try:
        return schemas[schema_name]
    except KeyError as exc:
        raise KeyError(f"Unknown OpenAPI schema component '{schema_name}'.") from exc


def parse_spec_dict(
    spec: dict,
    *,
    source: str = "agent-tools",
    category: str = "",
    path_prefix: str | None = None,
    require_alias: bool = False,
    alias_as_name: bool = False,
    synthesize_cli_tools: bool = True,
) -> list[ToolDef]:
    """Parse selected OpenAPI operations into sorted ToolDefs."""
    schemas = spec.get("components", {}).get("schemas", {})
    tools: list[ToolDef] = []

    for path, path_def in spec.get("paths", {}).items():
        if path_prefix is not None and not path.startswith(path_prefix):
            continue
        path_params = path_def.get("parameters", [])
        operations = [
            (method, method_def)
            for method, method_def in path_def.items()
            if method in _HTTP_METHODS
            and isinstance(method_def, dict)
            and _supports_cli(method_def)
            and not _is_retired_operation(path, method_def)
            and (not require_alias or method_def.get("x-alias"))
        ]
        for method, method_def in operations:
            alias = method_def.get("x-alias")
            # x-alias remains the public command name. Qualifying only the internal
            # name prevents registry collisions when methods share an API path.
            operation_name = (
                alias
                if alias_as_name and alias
                else _operation_name(
                    path,
                    method,
                    method_def,
                    shared_path=len(operations) > 1,
                )
            )
            tool = _parse_endpoint(
                path,
                method,
                method_def,
                schemas,
                path_params=path_params,
                name=operation_name,
                category=category or None,
                source=source,
            )
            if tool is not None:
                tools.append(tool)

    if synthesize_cli_tools:
        tools.extend(_synthesize_cli_tools(tools))

    return sorted(tools, key=lambda t: t.name)


def _synthesize_cli_tools(tools: list[ToolDef]) -> list[ToolDef]:
    """Add small CLI-only wrappers for existing tools when UX needs differ."""
    # If the spec already has a real list-bills endpoint, skip the synthetic
    # wrapper — it was only needed before core provided its own tool.
    if any(tool.name == "list-bills" for tool in tools):
        return []

    search_bills = next((tool for tool in tools if tool.name == "search-bills"), None)
    if search_bills is None:
        return []

    return [
        replace(
            search_bills,
            name="list-bills",
            summary="List bills without requiring a search query",
            description=(
                "List bills with optional filters. If no query is provided, "
                "returns the default bill enumeration."
            ),
            alias="list",
            params=[
                replace(
                    param,
                    description="Optional bill search query. Leave unset to list bills.",
                    required=True,
                    default="",
                )
                if param.name == "query"
                else param
                for param in search_bills.params
            ],
        )
    ]


def _parse_endpoint(
    path: str,
    method: str,
    method_def: dict,
    schemas: dict,
    *,
    path_params: list[dict] | None = None,
    name: str | None = None,
    category: str | None = None,
    source: str = "agent-tools",
) -> ToolDef | None:
    summary = method_def.get("summary", "")
    tool_name = name or _operation_name(path, method, method_def)
    category = category or _extract_category(method_def.get("tags", []))
    pagination = _infer_pagination(method, method_def, schemas, path_params or [])
    response_ref = _response_ref(method_def)
    all_parameters = [*(path_params or []), *method_def.get("parameters", [])]
    operation_params = _parse_operation_params(all_parameters, schemas)

    request_content_type, request_schema = _request_schema(method_def)
    request_ref = request_schema.get("$ref", "") if request_schema else ""
    if request_ref:
        schema_name = _request_schema_name(request_schema)
        schema_def = schemas.get(schema_name, {})
        body_location = (
            "form" if request_content_type == "multipart/form-data" else "body"
        )
        body_params = _parse_params(schema_def, schemas, location=body_location)
        return ToolDef(
            name=tool_name,
            path=path,
            http_method=method,
            summary=summary,
            description=schema_def.get("description", summary),
            category=category,
            alias=method_def.get("x-alias", ""),
            operation_id=method_def.get("operationId", ""),
            params=_sort_params([*operation_params, *body_params]),
            required_scopes=_extract_scopes(method_def),
            request_schema_name=schema_name,
            response_schema_name=response_ref.split("/")[-1] if response_ref else "",
            json_schema=_parse_input_json_schema(
                schema_def,
                all_parameters,
                schemas,
            ),
            request_content_type=request_content_type,
            source=source,
            pagination=pagination,
        )

    if request_schema:
        schema_name = _request_schema_name(request_schema)
        body_location = (
            "form" if request_content_type == "multipart/form-data" else "body"
        )
        body_params = _parse_params(request_schema, schemas, location=body_location)
        return ToolDef(
            name=tool_name,
            path=path,
            http_method=method,
            summary=summary,
            description=request_schema.get("description", summary),
            category=category,
            alias=method_def.get("x-alias", ""),
            operation_id=method_def.get("operationId", ""),
            params=_sort_params([*operation_params, *body_params]),
            required_scopes=_extract_scopes(method_def),
            request_schema_name=schema_name,
            response_schema_name=response_ref.split("/")[-1] if response_ref else "",
            json_schema=_parse_input_json_schema(
                request_schema,
                all_parameters,
                schemas,
            ),
            request_content_type=request_content_type,
            source=source,
            pagination=pagination,
        )

    return ToolDef(
        name=tool_name,
        path=path,
        http_method=method,
        summary=summary,
        description=method_def.get("description", summary),
        category=category,
        alias=method_def.get("x-alias", ""),
        operation_id=method_def.get("operationId", ""),
        params=_sort_params(operation_params),
        required_scopes=_extract_scopes(method_def),
        response_schema_name=response_ref.split("/")[-1] if response_ref else "",
        json_schema=_parse_operation_json_schema(all_parameters, schemas),
        source=source,
        pagination=pagination,
    )


_CURSOR_INPUTS = frozenset({"next_page_cursor", "page_cursor", "cursor", "start"})
_CURSOR_OUTPUTS = _CURSOR_INPUTS - {"start"} | {"next", "next_page", "next_cursor"}


def _pagination_schema(
    schema: dict, schemas: dict, seen: frozenset = frozenset()
) -> dict:
    """Resolve the relevant schema without silently merging conflicting contracts."""
    if not isinstance(schema, dict) or any(k in schema for k in ("oneOf", "anyOf")):
        raise ValueError("Ambiguous schema")
    result = {}
    fragments = list(schema.get("allOf", []))
    if "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/components/schemas/") or ref in seen:
            raise ValueError("Unresolved schema")
        name = ref.rsplit("/", 1)[-1]
        if name not in schemas:
            raise ValueError("Unresolved schema")
        fragments.insert(0, _pagination_schema(schemas[name], schemas, seen | {ref}))
    fragments.append({k: v for k, v in schema.items() if k not in {"$ref", "allOf"}})
    for fragment in fragments:
        if not isinstance(fragment, dict) or any(
            k in fragment for k in ("oneOf", "anyOf")
        ):
            raise ValueError("Ambiguous schema fragment")
        fragment = (
            _pagination_schema(fragment, schemas, seen)
            if "$ref" in fragment or "allOf" in fragment
            else fragment
        )
        for key, value in fragment.items():
            if key == "properties":
                props = result.setdefault(key, {})
                for name, prop in value.items():
                    if name in props and props[name] != prop:
                        raise ValueError("Conflicting property")
                    props[name] = prop
            elif (
                key in {"type", "enum", "format"}
                and key in result
                and result[key] != value
            ):
                raise ValueError("Conflicting scalar")
            else:
                result[key] = value
    return result


def _infer_pagination(
    method: str, operation: dict, schemas: dict, path_params: list
) -> PaginationSpec | None:
    """Recognize single-cursor and GET page-link patterns, independent of tool names."""
    try:
        content_type, body = _request_schema(operation)
        body = _pagination_schema(body, schemas)
        inputs = [
            (name, "body", prop) for name, prop in body.get("properties", {}).items()
        ]
        inputs.extend(
            (p["name"], p.get("in"), p.get("schema", {}))
            for p in [*path_params, *operation.get("parameters", [])]
        )
        candidates = [(n, loc, prop) for n, loc, prop in inputs if n in _CURSOR_INPUTS]
        if len(candidates) != 1:
            return None
        name, location, prop = candidates[0]
        scalar = _pagination_schema(prop, schemas).get("type")
        if (
            location not in {"body", "query"}
            or scalar not in {"string", "integer"}
            or content_type != "application/json"
        ):
            return None
        contracts = []
        for status, response in operation.get("responses", {}).items():
            if not str(status).startswith("2"):
                continue
            response_schema = (
                response.get("content", {}).get("application/json", {}).get("schema")
            )
            if response_schema is None:
                return None
            properties = _pagination_schema(response_schema, schemas).get(
                "properties", {}
            )
            if any(
                n.startswith("resume_") and n.removeprefix("resume_") in properties
                for n, _, _ in inputs
            ):
                return None
            outputs = [
                ((n,), _pagination_schema(p, schemas))
                for n, p in properties.items()
                if n in _CURSOR_OUTPUTS
            ]
            if "page" in properties:
                page = _pagination_schema(properties["page"], schemas).get(
                    "properties", {}
                )
                if "next" in page:
                    outputs.append(
                        (("page", "next"), _pagination_schema(page["next"], schemas))
                    )
            if len(outputs) != 1:
                return None
            path, output = outputs[0]
            strategy = "url" if path == ("page", "next") else "cursor"
            if strategy == "url":
                if (
                    method != "get"
                    or location != "query"
                    or output.get("type") != "string"
                ):
                    return None
            elif output.get("type") != scalar:
                return None
            contracts.append(PaginationSpec(strategy, path, name, location, scalar))
        return (
            contracts[0]
            if contracts and all(c == contracts[0] for c in contracts)
            else None
        )
    except (ValueError, KeyError, TypeError):
        return None


def _request_schema(method_def: dict) -> tuple[str, dict]:
    content = method_def.get("requestBody", {}).get("content", {})
    for content_type in ("application/json", "multipart/form-data"):
        schema = content.get(content_type, {}).get("schema")
        if isinstance(schema, dict):
            return content_type, schema
    return "application/json", {}


def _request_schema_name(request_schema: dict) -> str:
    if "$ref" in request_schema:
        return request_schema["$ref"].split("/")[-1]
    refs = [
        sub_schema["$ref"].split("/")[-1]
        for sub_schema in request_schema.get("allOf", [])
        if isinstance(sub_schema, dict) and "$ref" in sub_schema
    ]
    return "+".join(refs)


def _response_ref(method_def: dict) -> str:
    for status, response in method_def.get("responses", {}).items():
        if not str(status).startswith("2"):
            continue
        ref = _deep_get(response, "content", "application/json", "schema", "$ref")
        if ref:
            return ref
    return ""


def _extract_scopes(method_def: dict) -> list[str]:
    scopes: list[str] = []
    for sec_req in method_def.get("security", []):
        if "oauth2" in sec_req:
            scopes.extend(sec_req["oauth2"])
    return scopes


def _supports_cli(method_def: dict) -> bool:
    """Return True when the endpoint is exposed to the CLI platform.

    `x-platforms` is optional in older specs, so missing metadata defaults to
    visible for backwards compatibility.
    """

    platforms = method_def.get("x-platforms")
    if platforms is None:
        return True
    if isinstance(platforms, str):
        return platforms == _CLI_PLATFORM
    return _CLI_PLATFORM in platforms


def _parse_params(
    schema_def: dict, schemas: dict, *, location: str = "body"
) -> list[ToolParam]:
    """Convert schema properties into a sorted list of ToolParams (required first)."""
    schema_def = _flatten_object_schema(schema_def, schemas)
    required_names = set(schema_def.get("required", []))
    params: list[ToolParam] = []

    for name, prop in schema_def.get("properties", {}).items():
        param = _classify_property(name, prop, schemas)
        param.required = name in required_names
        param.location = location
        params.append(param)

    return _sort_params(params)


def _flatten_object_schema(
    schema_def: dict,
    schemas: dict,
    seen_refs: frozenset[str] = frozenset(),
) -> dict:
    """Merge top-level allOf object fragments for CLI flag generation."""
    if not isinstance(schema_def, dict):
        return {}

    if "$ref" in schema_def:
        ref_name = schema_def["$ref"].split("/")[-1]
        if ref_name in seen_refs:
            return {}
        resolved = _flatten_object_schema(
            schemas.get(ref_name, {}),
            schemas,
            seen_refs | frozenset({ref_name}),
        )
        return {**resolved, **{k: v for k, v in schema_def.items() if k != "$ref"}}

    if "allOf" not in schema_def:
        return schema_def

    merged = {k: v for k, v in schema_def.items() if k != "allOf"}
    properties: dict[str, Any] = dict(merged.get("properties", {}))
    required: list[str] = list(merged.get("required", []))

    for sub_schema in schema_def.get("allOf", []):
        flattened = _flatten_object_schema(sub_schema, schemas, seen_refs)
        properties.update(flattened.get("properties", {}))
        for name in flattened.get("required", []):
            if name not in required:
                required.append(name)

    merged["properties"] = properties
    if required:
        merged["required"] = required
    return merged


def _parse_operation_params(parameters: list[dict], schemas: dict) -> list[ToolParam]:
    """Convert OpenAPI path, query, and header parameters into ToolParams."""
    params: list[ToolParam] = []
    for p in parameters:
        location = p.get("in")
        if location not in {"path", "query", "header"}:
            continue
        name = p["name"]
        schema = p.get("schema", {})
        param = _classify_property(name, schema, schemas)
        param.flag = _param_flag_name(name, location)
        param.required = p.get("required", False)
        param.location = location
        param.description = p.get("description", "") or param.description
        params.append(param)
    return _sort_params(params)


def _param_flag_name(name: str, location: str) -> str:
    if location != "header":
        return name
    flag = name.lower()
    if flag.startswith("x-"):
        flag = flag[2:]
    return flag.replace("-", "_")


def _sort_params(params: list[ToolParam]) -> list[ToolParam]:
    return sorted(params, key=lambda p: (not p.required, p.name))


def _parse_input_json_schema(
    request_schema: dict,
    parameters: list[dict],
    schemas: dict,
) -> JsonSchema:
    """Build the raw --json schema across body, path, and query inputs."""
    result = _parse_json_schema(request_schema, schemas)
    operation_schema = _parse_operation_json_schema(parameters, schemas)
    result.properties.update(operation_schema.properties)
    return result


def _parse_operation_json_schema(
    parameters: list[dict],
    schemas: dict,
) -> JsonSchema:
    """Build an object schema for path and query operation parameters."""
    properties: dict[str, JsonSchema] = {}
    for p in parameters:
        if p.get("in") not in {"path", "query"}:
            continue
        properties[p["name"]] = _parse_json_schema(p.get("schema", {}), schemas)
    return JsonSchema(properties=properties)


def _parse_json_schema(
    schema: dict, schemas: dict, seen_refs: frozenset[str] = frozenset()
) -> JsonSchema:
    """Extract object property and enum metadata from an OpenAPI schema."""
    result = JsonSchema(nullable=schema.get("nullable") is True)

    if not isinstance(schema, dict):
        return JsonSchema()

    if "$ref" in schema:
        ref_name = schema["$ref"].split("/")[-1]
        if ref_name in seen_refs:
            return result
        ref_schema = _parse_json_schema(
            schemas.get(ref_name, {}), schemas, seen_refs | frozenset({ref_name})
        )
        ref_schema.nullable = ref_schema.nullable or result.nullable
        return ref_schema

    for sub_schema in schema.get("allOf", []):
        _merge_json_schema(result, _parse_json_schema(sub_schema, schemas, seen_refs))

    result.required_properties.update(schema.get("required", []))

    if "enum" in schema:
        result.enum_values = schema["enum"]

    result.additional_properties_allowed = (
        result.additional_properties_allowed
        and schema.get("additionalProperties") is not False
    )

    if schema.get("type") == "array":
        result.array_item = _parse_json_schema(schema.get("items", {}), schemas)

    for name, prop in schema.get("properties", {}).items():
        result.properties[name] = _parse_json_schema(prop, schemas, seen_refs)

    return result


def _merge_json_schema(target: JsonSchema, source: JsonSchema) -> None:
    """Merge allOf fragments into a single shallow validation schema."""
    target.properties.update(source.properties)
    target.required_properties.update(source.required_properties)
    target.additional_properties_allowed = (
        target.additional_properties_allowed and source.additional_properties_allowed
    )
    if target.enum_values is None:
        target.enum_values = source.enum_values
    if target.array_item is None:
        target.array_item = source.array_item
    target.nullable = target.nullable or source.nullable


def _classify_property(name: str, prop: dict, schemas: dict) -> ToolParam:
    """Classify a schema property into a ParamType.

    OpenAPI schemas use several patterns to represent types:
      - Simple types: {"type": "string"} → ParamType.STRING
      - Enums via allOf: {"allOf": [{"$ref": "..."}]} where ref has "enum" → ParamType.ENUM
      - Nested objects via allOf: same pattern but ref has "properties" → ParamType.OBJECT
      - Arrays: {"type": "array", "items": {...}} → depends on item type
    """
    desc = prop.get("description", "") or prop.get("title", "")
    default = prop.get("default")

    if prop.get("type") == "string" and prop.get("format") == "binary":
        return ToolParam(
            name=name,
            flag=name,
            description=desc,
            type=ParamType.FILE,
            default=default,
        )

    if "allOf" in prop:
        for sub in prop["allOf"]:
            if "$ref" in sub:
                return _resolve_ref(name, sub["$ref"], schemas, desc, default)
        return ToolParam(
            name=name,
            flag=name,
            description=desc,
            type=ParamType.OBJECT,
            default=default,
            is_complex=True,
        )

    if "$ref" in prop:
        return _resolve_ref(name, prop["$ref"], schemas, desc, default)

    if prop.get("type") == "array":
        return _classify_array(name, prop.get("items", {}), schemas, desc, default)

    # Boolean enum/const constraints still use boolean CLI flags. Treating
    # enum: [true] as a string enum breaks help rendering and serialization.
    if prop.get("type") == "boolean":
        return ToolParam(
            name=name,
            flag=name,
            description=desc,
            type=ParamType.BOOL,
            default=default,
        )

    # Inline enums (enum values directly on the property, not via $ref)
    if "enum" in prop:
        return ToolParam(
            name=name,
            flag=name,
            description=desc,
            type=ParamType.ENUM,
            default=default,
            enum_values=prop["enum"],
        )

    return ToolParam(
        name=name,
        flag=name,
        description=desc,
        type=_SIMPLE_TYPE_MAP.get(prop.get("type", "string"), ParamType.STRING),
        default=default,
    )


def _resolve_ref(
    name: str, ref: str, schemas: dict, desc: str, default: Any
) -> ToolParam:
    """Resolve a $ref to either an enum param or a complex object param."""
    ref_schema = schemas.get(ref.split("/")[-1], {})

    if ref_schema.get("type") == "string" and ref_schema.get("format") == "binary":
        return ToolParam(
            name=name,
            flag=name,
            description=desc,
            type=ParamType.FILE,
            default=default,
        )

    if ref_schema.get("type") == "boolean":
        return ToolParam(
            name=name,
            flag=name,
            description=desc,
            type=ParamType.BOOL,
            default=default,
        )

    if "enum" in ref_schema:
        return ToolParam(
            name=name,
            flag=name,
            description=desc,
            type=ParamType.ENUM,
            default=default,
            enum_values=ref_schema["enum"],
        )

    if ref_schema.get("type") in _SIMPLE_TYPE_MAP:
        return ToolParam(
            name=name,
            flag=name,
            description=desc,
            type=_SIMPLE_TYPE_MAP[ref_schema["type"]],
            default=default,
        )

    return ToolParam(
        name=name,
        flag=name,
        description=desc,
        type=ParamType.OBJECT,
        default=default,
        is_complex=True,
    )


def _classify_array(
    name: str, items: dict, schemas: dict, desc: str, default: Any
) -> ToolParam:
    """Classify an array property by its item type."""
    if "$ref" in items:
        ref_schema = schemas.get(items["$ref"].split("/")[-1], {})

        if "enum" in ref_schema:
            return ToolParam(
                name=name,
                flag=name,
                description=desc,
                type=ParamType.ENUM_ARRAY,
                default=default,
                enum_values=ref_schema["enum"],
            )

        if ref_schema.get("properties") or ref_schema.get("type") == "object":
            return ToolParam(
                name=name,
                flag=name,
                description=desc,
                type=ParamType.ARRAY,
                default=default,
                is_complex=True,
            )

    is_simple = items.get("type") in ("string", "integer", "boolean")
    return ToolParam(
        name=name,
        flag=name,
        description=desc,
        type=ParamType.ARRAY,
        default=default,
        is_complex=not is_simple,
    )


def extract_all_scopes(spec_path: Path) -> list[str]:
    """Extract scopes from all CLI-enabled operations in an OpenAPI spec."""
    with open(spec_path) as f:
        spec = json.load(f)

    scopes: set[str] = set()
    for path, path_def in spec.get("paths", {}).items():
        for method, method_def in path_def.items():
            if method.startswith("x-") or method not in _HTTP_METHODS:
                continue
            if not isinstance(method_def, dict):
                continue
            if not _supports_cli(method_def):
                continue
            if _is_retired_operation(path, method_def):
                continue
            scopes.update(_extract_scopes(method_def))

    return sorted(scopes)


def _deep_get(d: dict, *keys: str) -> str:
    """Walk nested dicts by key sequence, returning '' if any key is missing."""
    for key in keys:
        if not isinstance(d, dict):
            return ""
        d = d.get(key, {})
    return d if isinstance(d, str) else ""
