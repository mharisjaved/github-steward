"""Adversarial tests for the strict project-owned JCS boundary."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum, IntEnum, StrEnum
from fractions import Fraction
from uuid import UUID

import pytest

from github_steward.adapters.canonicalization.rfc8785 import (
    MAX_SAFE_INTEGER,
    MIN_SAFE_INTEGER,
    canonicalize,
)
from github_steward.domain.errors import CanonicalizationError


class ExampleEnum(Enum):
    VALUE = "value"


@dataclass
class ExampleDataclass:
    value: str


class ExampleObject:
    pass


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (MIN_SAFE_INTEGER, b"-9007199254740991"),
        (MAX_SAFE_INTEGER, b"9007199254740991"),
        (True, b"true"),
        (False, b"false"),
    ],
)
def test_safe_integer_boundaries_and_boolean_distinction(
    value: object,
    expected: bytes,
) -> None:
    assert canonicalize(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        MIN_SAFE_INTEGER - 1,
        MAX_SAFE_INTEGER + 1,
        0.0,
        float("nan"),
        float("inf"),
        Decimal("1"),
        Fraction(1, 2),
        b"{}",
        bytearray(b"{}"),
        memoryview(b"{}"),
        {"a"},
        frozenset({"a"}),
        datetime(2026, 1, 1),
        date(2026, 1, 1),
        UUID("00000000-0000-0000-0000-000000000000"),
        ExampleEnum.VALUE,
        ExampleDataclass("value"),
        ExampleObject(),
    ],
)
def test_every_unsupported_category_fails(value: object) -> None:
    with pytest.raises(CanonicalizationError):
        canonicalize(value)


class ExampleTextEnum(StrEnum):
    VALUE = "value"


class ExampleNumberEnum(IntEnum):
    VALUE = 1


@pytest.mark.parametrize(
    "value",
    [
        ExampleTextEnum.VALUE,
        ExampleNumberEnum.VALUE,
        [ExampleTextEnum.VALUE],
        {"key": ExampleNumberEnum.VALUE},
        {ExampleTextEnum.VALUE: 1},
    ],
)
def test_an_enum_that_is_also_text_or_a_number_is_refused(value: object) -> None:
    with pytest.raises(CanonicalizationError):
        canonicalize(value)


@pytest.mark.parametrize("wrap", [lambda inner: [inner], lambda inner: {"a": inner}])
def test_a_value_that_is_nested_too_deeply_is_refused(
    wrap: Callable[[object], object],
) -> None:
    value: object = 1
    for _ in range(100_000):
        value = wrap(value)
    with pytest.raises(CanonicalizationError, match="nested too deeply"):
        canonicalize(value)


def test_non_string_mapping_key_fails() -> None:
    with pytest.raises(CanonicalizationError):
        canonicalize({1: "value"})


@pytest.mark.parametrize("value", ["\ud800", "prefix\udfff", {"\ud800": "x"}])
def test_lone_surrogates_fail(value: object) -> None:
    with pytest.raises(CanonicalizationError):
        canonicalize(value)


def test_json_text_is_a_string_and_is_never_parsed() -> None:
    assert canonicalize('{"duplicate":1,"duplicate":2}') == (
        b'"{\\"duplicate\\":1,\\"duplicate\\":2}"'
    )


def test_cyclic_values_fail_closed() -> None:
    sequence: list[object] = []
    sequence.append(sequence)
    with pytest.raises(CanonicalizationError):
        canonicalize(sequence)
    mapping: dict[str, object] = {}
    mapping["self"] = mapping
    with pytest.raises(CanonicalizationError):
        canonicalize(mapping)


@pytest.mark.parametrize("value", ["a\0b", ["a\0b"], {"a\0b": 1}, {"a": "\0"}])
def test_a_sign_that_postgresql_cannot_save_is_refused(value: object) -> None:
    with pytest.raises(CanonicalizationError):
        canonicalize(value)
    assert canonicalize("a\x01b") == b'"a\\u0001b"'
