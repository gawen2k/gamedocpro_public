"""Typed, read-only sheet queries and bounded formula evaluation over originals.

The disposable ResourceIndex is acquired with the workspace read lock. Pagination
binds to exact original bytes, including formula lookup dependencies; it never
rewrites JSONL shards or treats browser page ordering as full-sheet ordering.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass
from decimal import (
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    Decimal,
    DecimalException,
    Inexact,
    localcontext,
)
from functools import cmp_to_key
from typing import Annotated, Literal, NoReturn, Self

from pydantic import Field, model_validator

from gdp.contracts import (
    Column,
    Digest,
    FormulaCall,
    FormulaColumn,
    FormulaLiteral,
    FormulaNode,
    Id,
    Scalar,
    SheetSchema,
    SortSpec,
    Status,
    StrictModel,
    json_digest,
    require_prefix,
)
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex
from gdp.sheet_codec import file_digest, load_json

_MAX_NODES = 512
_MAX_DEPTH = 32
_PRECISION = 256
_MAX_STEPS = 5_000_000
_MAX_RESULT_BYTES = 16 * 1024 * 1024
_DECIMAL_LITERAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?\Z")
_ROUNDING = {"half_even": ROUND_HALF_EVEN, "half_up": ROUND_HALF_UP, "down": ROUND_DOWN}
FormulaValue = str | int | bool | Decimal | None


class SheetPredicate(StrictModel):
    op: Literal["eq", "ne", "lt", "lte", "gt", "gte", "contains", "in", "is_null"]
    column_id: Id
    value: Scalar = None
    values: list[Scalar] | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def shape(self) -> Self:
        require_prefix(self.column_id, "col")
        if self.op == "in":
            if self.values is None or "value" in self.model_fields_set:
                raise ValueError("in requires values, excluding value")
        elif self.values is not None:
            raise ValueError("only in accepts values")
        elif self.op == "is_null":
            if self.value is not None and type(self.value) is not bool:
                raise ValueError("is_null accepts null or a boolean")
        elif "value" not in self.model_fields_set:
            raise ValueError("comparison requires value")
        return self


class SheetFilterGroup(StrictModel):
    op: Literal["all", "any", "and", "or"]
    children: list[SheetFilter] = Field(min_length=1, max_length=64)


SheetFilter = Annotated[SheetPredicate | SheetFilterGroup, Field(discriminator="op")]
SheetFilterGroup.model_rebuild()


class SheetAggregate(StrictModel):
    op: Literal["count", "sum", "min", "max", "avg"]
    column_id: Id | None = None
    alias: Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")]

    @model_validator(mode="after")
    def target(self) -> Self:
        if self.column_id is not None:
            require_prefix(self.column_id, "col")
        if self.op != "count" and self.column_id is None:
            raise ValueError("aggregate requires column_id")
        return self


def _bounded_tree(value: object, child_key: str) -> None:
    """Check untrusted trees before Pydantic recursively constructs their nodes."""
    pending = [(value, 0)]
    nodes = 0
    while pending:
        node, depth = pending.pop()
        nodes += 1
        if depth > _MAX_DEPTH or nodes > _MAX_NODES:
            raise ValueError("AST exceeds depth or node limit")
        if isinstance(node, dict):
            children = node.get(child_key)
            if isinstance(children, list):
                pending.extend((child, depth + 1) for child in children)


class SheetQueryInput(StrictModel):
    expected_schema_digest: Digest | None = None
    where: SheetFilter | None = None
    order_by: list[SortSpec] = Field(default_factory=list, max_length=64)
    columns: list[Id] | None = Field(default=None, min_length=1, max_length=256)
    limit: Annotated[int, Field(ge=1, le=1000)] = 100
    cursor: Annotated[str, Field(min_length=1, max_length=4096)] | None = None
    include_archived: bool = False
    aggregate: list[SheetAggregate] = Field(default_factory=list, max_length=32)

    @model_validator(mode="before")
    @classmethod
    def tree_limit(cls, value: object) -> object:
        if isinstance(value, dict) and value.get("where") is not None:
            _bounded_tree(value["where"], "children")
        return value

    @model_validator(mode="after")
    def unique_fields(self) -> Self:
        if self.columns is not None:
            if len(set(self.columns)) != len(self.columns):
                raise ValueError("duplicate returned column")
            for column in self.columns:
                require_prefix(column, "col")
        if len({item.column_id for item in self.order_by}) != len(self.order_by):
            raise ValueError("duplicate sort column")
        if len({item.alias for item in self.aggregate}) != len(self.aggregate):
            raise ValueError("duplicate aggregate alias")
        return self


class SheetCellError(StrictModel):
    code: str
    message: str


class SheetQueryRow(StrictModel):
    row_id: Id
    status: Status
    digest: Digest
    values: dict[Id, Scalar]
    errors: dict[Id, SheetCellError] = Field(default_factory=dict)


class SheetQueryResult(StrictModel):
    sheet_id: Id
    schema_digest: Digest
    query_digest: Digest
    manifest_digest: Digest
    generation: Annotated[int, Field(ge=0)]
    total_count: Annotated[int, Field(ge=0)]
    archived_count: Annotated[int, Field(ge=0)]
    matched_count: Annotated[int, Field(ge=0)]
    returned_count: Annotated[int, Field(ge=0)]
    offset: Annotated[int, Field(ge=0)]
    limit: Annotated[int, Field(ge=1, le=1000)]
    next_cursor: str | None
    columns: list[Id]
    rows: list[SheetQueryRow]
    aggregates: dict[str, Scalar]


@dataclass
class _FormulaFailure(Exception):
    code: str
    message: str


def _number(value: FormulaValue) -> Decimal:
    if type(value) is int:
        result = Decimal(value)
    elif isinstance(value, Decimal):
        result = value
    elif isinstance(value, str) and len(value) <= _PRECISION + 2 and _DECIMAL_LITERAL.fullmatch(value):
        result = Decimal(value)
    elif value is None:
        raise _FormulaFailure("formula_null", "계산에 필요한 값이 null입니다.")
    else:
        raise _FormulaFailure("formula_type", "숫자 계산에는 정수 또는 decimal 값이 필요합니다.")
    if not result.is_finite() or len(result.as_tuple().digits) > _PRECISION or abs(result.adjusted()) > _PRECISION:
        raise _FormulaFailure("formula_precision", "지원하는 decimal 정밀도 범위를 넘었습니다.")
    return result


def _scalar(value: FormulaValue, column: Column | None = None) -> Scalar:
    if isinstance(value, Decimal):
        if column is not None and column.constraints.scale is not None:
            scale = column.constraints.scale
            rounding = _ROUNDING[column.constraints.rounding or "half_even"]
            with localcontext() as context:
                context.prec = _PRECISION
                value = value.quantize(Decimal(1).scaleb(-scale), rounding=rounding)
            return format(value.copy_abs() if value.is_zero() else value, f".{scale}f")
        _number(value)
        # Decimal results remain decimal strings, including very large integral results.
        result = format(value.copy_abs() if value.is_zero() else value, "f")
        return result.rstrip("0").rstrip(".") if "." in result else result
    if type(value) is int and not -9007199254740991 <= value <= 9007199254740991:
        return str(value)
    return value


class FormulaEvaluator:
    """Evaluate only the versioned FormulaNode contract, with no executable code."""

    def __init__(self, index: ResourceIndex) -> None:
        self.index = index
        self.steps = 0
        self.dependency_files: set[str] = set()
        self.cache: dict[tuple[str, str, str], FormulaValue | _FormulaFailure] = {}
        self.active: set[tuple[str, str, str]] = set()
        self.column_maps = {
            sheet_id: {column.id: column for column in record.schema.columns}
            for sheet_id, record in index.schemas.items()
        }

    def tick(self) -> None:
        self.steps += 1
        if self.steps > _MAX_STEPS:
            _fail("query_complexity", "조회 계산량 한도를 넘었습니다. 조건 또는 계산식을 줄여 주세요.")

    def cell(self, sheet_id: str, row_id: str, column_id: str) -> FormulaValue:
        self.tick()
        key = sheet_id, row_id, column_id
        if key in self.cache:
            found = self.cache[key]
            if isinstance(found, _FormulaFailure):
                raise found
            return found
        if key in self.active:
            raise _FormulaFailure("formula_cycle", "계산 참조가 순환합니다.")
        if len(self.active) >= _MAX_DEPTH:
            raise _FormulaFailure("formula_depth", "계산 참조 깊이를 넘었습니다.")
        column = self.column_maps.get(sheet_id, {}).get(column_id)
        row = self.index.rows.get(sheet_id, {}).get(row_id)
        if sheet_id in self.index.resources:
            self.dependency_files.add(self.index.resources[sheet_id].path)
        if row_id in self.index.resources:
            self.dependency_files.add(self.index.resources[row_id].path)
        if column is None or row is None:
            raise _FormulaFailure("formula_reference", "계산식의 행 또는 열 참조를 찾을 수 없습니다.")
        self.active.add(key)
        try:
            if column.kind == "formula":
                if column.formula is None:
                    raise _FormulaFailure("formula_reference", "계산식 AST가 없습니다.")
                _bounded_tree(column.formula.model_dump(mode="json"), "args")
                result = self._node(column.formula, sheet_id, row_id, depth=0,
                                    rounded=column.constraints.scale is not None)
                if isinstance(result, Decimal) and column.constraints.scale is not None:
                    with localcontext() as context:
                        context.prec = _PRECISION
                        result = result.quantize(
                            Decimal(1).scaleb(-column.constraints.scale),
                            rounding=_ROUNDING[column.constraints.rounding or "half_even"],
                        )
                # Validate representability here so dependent formula cells see the same error.
                _scalar(result, column)
            else:
                result = row.row.values[column_id]
                if column.kind == "decimal" and result is not None:
                    # Stored decimals have already passed canonical validation.
                    # Comparisons retain every digit; calculation limits apply
                    # only when an arithmetic formula consumes this value.
                    assert isinstance(result, str)
                    result = Decimal(result)
            self.cache[key] = result
            return result
        except _FormulaFailure as failure:
            self.cache[key] = failure
            raise
        except ProjectError:
            raise
        except (ValueError, DecimalException) as failure:
            error = _FormulaFailure("formula_precision", "계산식의 깊이 또는 정밀도 한도를 넘었습니다.")
            self.cache[key] = error
            raise error from failure
        finally:
            self.active.remove(key)

    def _node(
        self, node: FormulaNode, sheet_id: str, row_id: str, *, depth: int, rounded: bool = False
    ) -> FormulaValue:
        self.tick()
        if depth > _MAX_DEPTH:
            raise _FormulaFailure("formula_depth", "계산식 참조 깊이를 넘었습니다.")
        if isinstance(node, FormulaLiteral):
            return node.value
        if isinstance(node, FormulaColumn):
            return self.cell(sheet_id, row_id, node.column_id)
        assert isinstance(node, FormulaCall)
        operation = node.op
        if operation == "coalesce":
            for item in node.args:
                value = self._node(item, sheet_id, row_id, depth=depth + 1, rounded=rounded)
                if value is not None:
                    return value
            return None
        if operation == "lookup":
            if len(node.args) not in {2, 3}:
                raise _FormulaFailure("formula_arity", "lookup에는 row ID와 column ID가 필요합니다.")
            args = [self._node(item, sheet_id, row_id, depth=depth + 1) for item in node.args]
            target_row, target_column = args[-2:]
            if not isinstance(target_row, str) or not isinstance(target_column, str):
                raise _FormulaFailure("formula_reference", "lookup 대상은 고정 행·열 ID여야 합니다.")
            target_sheet = self.index.row_sheets.get(target_row)
            if target_sheet is None or (len(args) == 3 and args[0] != target_sheet):
                raise _FormulaFailure("formula_reference", "lookup 대상 행 또는 시트가 없습니다.")
            return self.cell(target_sheet, target_row, target_column)
        if operation == "round":
            if len(node.args) != 2:
                raise _FormulaFailure("formula_arity", "round에는 숫자와 소수 자릿수가 필요합니다.")
            places = self._node(node.args[1], sheet_id, row_id, depth=depth + 1)
            if type(places) is not int or not 0 <= places <= 28:
                raise _FormulaFailure("formula_type", "round 자릿수는 0~28 정수여야 합니다.")
            with localcontext() as context:
                context.prec = _PRECISION
                context.traps[Inexact] = False
                value = _number(self._node(node.args[0], sheet_id, row_id, depth=depth + 1, rounded=True))
                return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
        args = [self._node(item, sheet_id, row_id, depth=depth + 1, rounded=rounded) for item in node.args]
        if operation in {"eq", "lt", "lte", "gt", "gte"}:
            if len(args) != 2:
                raise _FormulaFailure("formula_arity", "비교식에는 두 값이 필요합니다.")
            left, right = args
            if left is None or right is None:
                if operation == "eq":
                    return left is None and right is None
                raise _FormulaFailure("formula_null", "null 값을 크기로 비교할 수 없습니다.")
            if isinstance(left, Decimal) or isinstance(right, Decimal) or type(left) is int or type(right) is int:
                left, right = _number(left), _number(right)
            elif type(left) is not type(right):
                raise _FormulaFailure("formula_type", "비교 값의 종류가 다릅니다.")
            comparison = _compare_values(left, right)
            return {"eq": comparison == 0, "lt": comparison < 0, "lte": comparison <= 0, "gt": comparison > 0, "gte": comparison >= 0}[operation]
        if operation in {"subtract", "divide"} and len(args) != 2:
            raise _FormulaFailure("formula_arity", "뺄셈과 나눗셈에는 두 값이 필요합니다.")
        numbers = [_number(item) for item in args]
        with localcontext() as context:
            context.prec = _PRECISION
            context.traps[Inexact] = not rounded
            if operation == "add":
                value = sum(numbers, Decimal(0))
            elif operation == "subtract":
                value = numbers[0] - numbers[1]
            elif operation == "multiply":
                value = Decimal(1)
                for number in numbers:
                    value *= number
            elif operation == "divide":
                if numbers[1].is_zero():
                    raise _FormulaFailure("formula_divide_by_zero", "0으로 나눌 수 없습니다.")
                value = numbers[0] / numbers[1]
            elif operation == "min":
                value = min(numbers)
            elif operation == "max":
                value = max(numbers)
            else:
                raise _FormulaFailure("formula_operation", "지원하지 않는 계산식입니다.")
            return _number(value)


def _fail(code: str, message: str, status: int = 422) -> NoReturn:
    raise ProjectError(code, message, status)


def _compare_values(left: FormulaValue, right: FormulaValue) -> int:
    if left is None or right is None:
        return 0 if left is None and right is None else (1 if left is None else -1)
    if type(left) is not type(right) and not (
        isinstance(left, Decimal) and type(right) is int
        or isinstance(right, Decimal) and type(left) is int
    ):
        raise _FormulaFailure("formula_type", "비교 값의 종류가 다릅니다.")
    return (left > right) - (left < right)  # type: ignore[operator]


def _operand(column: Column, value: Scalar) -> FormulaValue:
    if value is None:
        return None
    if column.kind == "integer":
        if type(value) is not int or not -9007199254740991 <= value <= 9007199254740991:
            _fail("query_type", "정수 열의 조건은 안전 정수여야 합니다.")
    elif column.kind == "boolean":
        if type(value) is not bool:
            _fail("query_type", "boolean 열의 조건은 true 또는 false여야 합니다.")
    elif column.kind == "decimal":
        scale = column.constraints.scale
        pattern = r"-?(?:0|[1-9][0-9]*)" + (rf"\.[0-9]{{{scale}}}" if scale else "")
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            _fail("query_type", "decimal 조건은 스키마 자릿수의 decimal 문자열이어야 합니다.")
        if value.startswith("-") and Decimal(value).is_zero():
            _fail("query_type", "decimal 조건의 0은 음수 부호 없이 저장 형식으로 표현해 주세요.")
        return Decimal(value)
    elif column.kind == "formula":
        return value
    elif not isinstance(value, str):
        _fail("query_type", "문자열 열의 조건은 문자열이어야 합니다.")
    elif column.kind in {"ref", "asset_ref"}:
        prefix = "asset" if column.kind == "asset_ref" else column.constraints.ref_kind
        if not re.fullmatch(rf"{prefix}_[A-Za-z0-9][A-Za-z0-9_-]*", value):
            _fail("query_type", "참조 열의 조건은 대상 종류에 맞는 고정 ID여야 합니다.")
    return value


def _validate_filter(node: SheetFilter | None, columns: dict[str, Column]) -> None:
    if node is None:
        return
    if isinstance(node, SheetFilterGroup):
        for child in node.children:
            _validate_filter(child, columns)
        return
    column = columns.get(node.column_id)
    if column is None:
        _fail("query_column", "조회 조건의 열 ID가 없습니다.")
    if node.op == "contains" and column.kind != "text":
        _fail("query_type", "contains는 text 열에만 사용할 수 있습니다.")
    if node.op in {"lt", "lte", "gt", "gte"} and column.kind in {"boolean", "asset_ref", "ref"}:
        _fail("query_type", "이 열 종류에는 크기 비교를 사용할 수 없습니다.")
    if node.op != "is_null":
        values = node.values if node.op == "in" else [node.value]
        assert values is not None
        for value in values:
            _operand(column, value)
        if node.op not in {"eq", "ne", "in"} and node.value is None:
            _fail("query_type", "null 비교에는 eq, ne 또는 is_null을 사용해 주세요.")


def validate_query(schema: SheetSchema, payload: SheetQueryInput) -> list[str]:
    """Validate query meaning independently of storage and row contents.

    A filter operand is a comparison value, not a proposed cell edit: an integer
    outside a column's storage minimum/maximum is a valid filter boundary.
    """
    columns = {column.id: column for column in schema.columns}
    selected = payload.columns if payload.columns is not None else list(columns)
    required = [*selected, *(item.column_id for item in payload.order_by),
                *(item.column_id for item in payload.aggregate if item.column_id)]
    if any(column_id not in columns for column_id in required):
        _fail("query_column", "조회에 지정한 열 ID가 없습니다.")
    _validate_filter(payload.where, columns)
    return selected


def _query_cell(evaluator: FormulaEvaluator, sheet_id: str, row_id: str, column_id: str) -> FormulaValue:
    try:
        return evaluator.cell(sheet_id, row_id, column_id)
    except _FormulaFailure as error:
        _fail(error.code, f"조회 판단에 사용한 계산 셀 {row_id}/{column_id}: {error.message}")


def _matches(node: SheetFilter | None, evaluator: FormulaEvaluator, sheet_id: str, row_id: str) -> bool:
    evaluator.tick()
    if node is None:
        return True
    if isinstance(node, SheetFilterGroup):
        matches = (_matches(child, evaluator, sheet_id, row_id) for child in node.children)
        return all(matches) if node.op in {"all", "and"} else any(matches)
    column = evaluator.column_maps[sheet_id][node.column_id]
    value = _query_cell(evaluator, sheet_id, row_id, node.column_id)
    if node.op == "is_null":
        return (value is None) if node.value is not False else (value is not None)
    if node.op == "in":
        assert node.values is not None
        return any(_predicate_compare("eq", value, _operand(column, item)) for item in node.values)
    return _predicate_compare(node.op, value, _operand(column, node.value))


def _predicate_compare(operation: str, left: FormulaValue, right: FormulaValue) -> bool:
    if operation == "contains":
        return isinstance(left, str) and isinstance(right, str) and right in left
    if left is None or right is None:
        same = left is None and right is None
        return same if operation == "eq" else not same if operation == "ne" else False
    try:
        if isinstance(left, Decimal) and not isinstance(right, Decimal):
            right = _number(right)
        comparison = _compare_values(left, right)
    except _FormulaFailure as failure:
        _fail("query_type", failure.message)
    return {"eq": comparison == 0, "ne": comparison != 0, "lt": comparison < 0,
            "lte": comparison <= 0, "gt": comparison > 0, "gte": comparison >= 0}[operation]


def _row_display(index: ResourceIndex, evaluator: FormulaEvaluator, sheet_id: str, row_id: str, columns: list[str]) -> SheetQueryRow:
    record = index.rows[sheet_id][row_id]
    values: dict[str, Scalar] = {}
    errors: dict[str, SheetCellError] = {}
    for column_id in columns:
        column = evaluator.column_maps[sheet_id][column_id]
        try:
            result = evaluator.cell(sheet_id, row_id, column_id)
            # Preserve original fixed scale strings for stored decimal columns.
            values[column_id] = record.row.values[column_id] if column.kind != "formula" else _scalar(result, column)
        except _FormulaFailure as failure:
            errors[column_id] = SheetCellError(code=failure.code, message=failure.message)
    return SheetQueryRow(row_id=row_id, status=record.row.status, digest=record.digest, values=values, errors=errors)


def _manifest(index: ResourceIndex, sheet_id: str, dependencies: set[str]) -> str:
    # Main-sheet shards and the actually consulted lookup files bind every page
    # to original bytes, including external edits that change only formatting.
    paths = {index.resources[sheet_id].path,
             *(path for path in index.shards if path.startswith(f"sheets/{sheet_id}/rows/")),
             *dependencies}
    return json_digest({
        "sheet_id": sheet_id,
        "files": [{"path": path, "digest": file_digest(index.files[path])} for path in sorted(paths)],
    })


def _cursor(query_digest: str, manifest: str, generation: int, offset: int, *, context: dict[str, str] | None = None) -> str:
    value: dict[str, object] = {"v": 2 if context is not None else 1, "query": query_digest,
                              "manifest": manifest, "generation": generation, "offset": offset}
    if context is not None:
        value["context"] = context
    source = json.dumps(value, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(source).decode().rstrip("=")


def _cursor_offset(cursor: str | None, query_digest: str, manifest: str, generation: int, *, context: dict[str, str] | None = None) -> int:
    if cursor is None:
        return 0
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        value = load_json(raw)
    except (ValueError, UnicodeError, binascii.Error, RecursionError) as error:
        raise ProjectError("query_cursor", "조회 cursor 형식이 올바르지 않습니다.") from error
    fields = {"v", "query", "manifest", "generation", "offset"}
    if context is not None:
        fields.add("context")
    if (not isinstance(value, dict) or set(value) != fields
            or type(value["v"]) is not int or value["v"] != (2 if context is not None else 1)
            or type(value["offset"]) is not int or not 0 <= value["offset"] <= 100_000_000
            or type(value["generation"]) is not int):
        _fail("query_cursor", "조회 cursor 형식이 올바르지 않습니다.")
    if context is not None:
        previous = value["context"]
        if (not isinstance(previous, dict) or set(previous) != {"view_id", "view_digest"}
                or any(not isinstance(item, str) for item in previous.values())):
            _fail("query_cursor", "보기 cursor 형식이 올바르지 않습니다.")
        if previous["view_id"] != context["view_id"]:
            _fail("query_cursor", "이 cursor는 다른 저장된 보기에 속합니다.")
        if previous["view_digest"] != context["view_digest"]:
            _fail("stale_view", "페이지를 읽은 뒤 저장된 보기가 변경되었습니다. 처음부터 다시 조회해 주세요.", 412)
    if value["query"] != query_digest:
        _fail("query_cursor", "이 cursor는 다른 조회 조건에 속합니다.")
    if value["manifest"] != manifest or value["generation"] != generation:
        _fail("stale_cursor", "페이지를 읽은 뒤 시트 원본이 변경되었습니다. 처음부터 다시 조회해 주세요.", 412)
    return int(value["offset"])


def _aggregates(specs: list[SheetAggregate], evaluator: FormulaEvaluator, sheet_id: str, row_ids: list[str]) -> dict[str, Scalar]:
    output: dict[str, Scalar] = {}
    for spec in specs:
        if spec.column_id is None:
            output[spec.alias] = len(row_ids)
            continue
        column = evaluator.column_maps[sheet_id][spec.column_id]
        if spec.op in {"sum", "avg"} and column.kind not in {"integer", "decimal", "formula"}:
            _fail("query_type", "sum과 avg는 숫자 열에만 사용할 수 있습니다.")
        values = [_query_cell(evaluator, sheet_id, row_id, spec.column_id) for row_id in row_ids]
        present = [value for value in values if value is not None]
        if spec.op == "count":
            output[spec.alias] = len(present)
            continue
        if not present:
            output[spec.alias] = None
            continue
        try:
            with localcontext() as context:
                context.prec = _PRECISION
                context.traps[Inexact] = True
                if spec.op in {"sum", "avg"}:
                    numbers = [_number(value) for value in present]
                    result: FormulaValue = sum(numbers, Decimal(0))
                    if spec.op == "avg":
                        result = result / Decimal(len(numbers))
                    elif column.kind == "integer":
                        result = int(result)
                else:
                    comparator = cmp_to_key(_compare_values)
                    result = min(present, key=comparator) if spec.op == "min" else max(present, key=comparator)
                output[spec.alias] = _scalar(result, column if column.kind == "decimal" and spec.op != "avg" else None)
        except (_FormulaFailure, DecimalException) as failure:
            raise ProjectError("query_precision", "집계 값의 종류 또는 decimal 정밀도를 지원하지 않습니다.") from failure
    return output


def query_sheet(engine: MutationEngine, sheet_id: str, payload: SheetQueryInput) -> SheetQueryResult:
    with engine.storage.read_batch():
        index = engine._index()
        return _query_index(engine, index, sheet_id, payload)


def _query_index(
    engine: MutationEngine, index: ResourceIndex, sheet_id: str, payload: SheetQueryInput,
    *, cursor_context: dict[str, str] | None = None, dependency_files: set[str] | None = None,
) -> SheetQueryResult:
    """Execute against a caller-owned index while its read batch stays locked.

    Saved-view resolution reuses this exact snapshot rather than refreshing an
    index between reading the view definition and reading its sheet rows.
    """
    with engine.storage.read_batch():
        index.get(sheet_id, "sheet")
        schema = index.schemas[sheet_id]
        if payload.expected_schema_digest is not None and payload.expected_schema_digest != schema.digest:
            _fail("stale_digest", "읽은 시트 스키마가 변경되었습니다.", 412)
        evaluator = FormulaEvaluator(index)
        column_map = evaluator.column_maps[sheet_id]
        selected_columns = validate_query(schema.schema, payload)
        query_identity = {"sheet_id": sheet_id, **payload.model_dump(mode="json", exclude={"cursor", "expected_schema_digest"})}
        if cursor_context is not None:
            query_identity["view_id"] = cursor_context["view_id"]
        query_digest = json_digest(query_identity)
        generation = engine._generation()
        records = index.rows[sheet_id]
        matched = [row_id for row_id, record in records.items()
                   if (payload.include_archived or record.row.status != "archived")
                   and _matches(payload.where, evaluator, sheet_id, row_id)]

        def compare(left_id: str, right_id: str) -> int:
            for sort in payload.order_by:
                left = _query_cell(evaluator, sheet_id, left_id, sort.column_id)
                right = _query_cell(evaluator, sheet_id, right_id, sort.column_id)
                try:
                    order = _compare_values(left, right)
                except _FormulaFailure as failure:
                    _fail("query_type", failure.message)
                # Null is last in both directions; row ID is ascending in both.
                if order:
                    return order if left is None or right is None or sort.direction == "asc" else -order
            return (left_id > right_id) - (left_id < right_id)

        matched.sort(key=cmp_to_key(compare))
        # Resolve display formula dependencies across the matched set so the
        # same unchanged query has one manifest on all its pages. Only the
        # requested page's values are returned to the browser.
        formula_columns = [column_id for column_id in selected_columns if column_map[column_id].kind == "formula"]
        for row_id in matched:
            for column_id in formula_columns:
                try:
                    evaluator.cell(sheet_id, row_id, column_id)
                except _FormulaFailure:
                    pass  # The page represents these failures as error cells.
        aggregates = _aggregates(payload.aggregate, evaluator, sheet_id, matched)
        manifest = _manifest(index, sheet_id, evaluator.dependency_files | (dependency_files or set()))
        offset = _cursor_offset(payload.cursor, query_digest, manifest, generation, context=cursor_context)
        page = matched[offset:offset + payload.limit]
        rows = [_row_display(index, evaluator, sheet_id, row_id, selected_columns) for row_id in page]
        if not index.is_current():
            _fail("stale_digest", "조회 중 외부에서 시트 원본이 변경되었습니다.", 412)
        next_offset = offset + len(page)
        result = SheetQueryResult(
            sheet_id=sheet_id, schema_digest=schema.digest, query_digest=query_digest,
            manifest_digest=manifest, generation=generation, total_count=len(records),
            archived_count=sum(record.row.status == "archived" for record in records.values()),
            matched_count=len(matched), returned_count=len(page), offset=offset, limit=payload.limit,
            next_cursor=_cursor(query_digest, manifest, generation, next_offset, context=cursor_context) if next_offset < len(matched) else None,
            columns=selected_columns, rows=rows, aggregates=aggregates,
        )
        if len(result.model_dump_json().encode("utf-8")) > _MAX_RESULT_BYTES:
            _fail("query_result_size", "조회 응답 한도를 넘었습니다. 반환 열 또는 페이지 크기를 줄여 주세요.")
        return result


def rows_by_id(engine: MutationEngine, sheet_id: str, row_ids: list[str]) -> list[SheetQueryRow]:
    if not 1 <= len(row_ids) <= 1000 or len(set(row_ids)) != len(row_ids):
        _fail("query_range", "서로 다른 행 ID를 1~1,000개 지정해 주세요.")
    with engine.storage.read_batch():
        index = engine._index()
        index.get(sheet_id, "sheet")
        if any(row_id not in index.rows[sheet_id] for row_id in row_ids):
            _fail("resource_missing", "지정한 행이 이 시트에 없습니다.", 404)
        evaluator = FormulaEvaluator(index)
        columns = list(evaluator.column_maps[sheet_id])
        result = [_row_display(index, evaluator, sheet_id, row_id, columns) for row_id in row_ids]
        if len(json.dumps([row.model_dump(mode="json") for row in result], ensure_ascii=False).encode("utf-8")) > _MAX_RESULT_BYTES:
            _fail("query_result_size", "행 조회 응답 한도를 넘었습니다. 조회 행 수를 줄여 주세요.")
        if not index.is_current():
            _fail("stale_digest", "행을 읽는 중 외부에서 원본이 변경되었습니다.", 412)
        return result
