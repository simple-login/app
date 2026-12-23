"""Statements must be cacheable by SQLAlchemy: a TypeDecorator without
``cache_ok = True`` disables the compiled-statement cache for every statement
using its columns (SAWarning "will not produce a cache key")."""

import warnings

import pytest
from sqlalchemy import exc, select, types
from sqlalchemy.engine.default import CACHE_HIT
from sqlalchemy.sql.cache_key import NO_CACHE

from app.db import Session
from app.models import (
    AliasDeleteReason,
    Base,
    IntEnumType,
    Job,
    JobPriority,
)


def _type_decorator_columns():
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if isinstance(column.type, types.TypeDecorator):
                yield pytest.param(column, id=f"{table.name}.{column.name}")


@pytest.mark.parametrize("column", list(_type_decorator_columns()))
def test_custom_column_types_are_cacheable(column):
    with warnings.catch_warnings():
        warnings.simplefilter("error", exc.SAWarning)
        assert column.type._static_cache_key is not NO_CACHE


def test_int_enum_type_cache_key_includes_the_enum():
    assert (
        IntEnumType(JobPriority)._static_cache_key
        != IntEnumType(AliasDeleteReason)._static_cache_key
    )
    assert (
        IntEnumType(JobPriority)._static_cache_key
        == IntEnumType(JobPriority)._static_cache_key
    )


def test_statement_with_int_enum_column_hits_the_cache(flask_client):
    hits = []
    for priority in (JobPriority.Low, JobPriority.High, JobPriority.Low):
        stmt = select(Job.id).where(Job.priority == priority)
        result = Session.connection().execute(stmt)
        result.all()
        hits.append(result.context.cache_hit == CACHE_HIT)
    assert hits[1:] == [True, True]
