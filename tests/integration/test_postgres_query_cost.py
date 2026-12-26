"""
Tope del costo estimado (MAX_QUERY_COST) contra un PostgreSQL real. Solo con POSTGRES_INTEGRATION=1
(la CI levanta un servicio de PostgreSQL; en local, apunta POSTGRES_TEST_URL a una base desechable).

Comprueba lo que el motor simulado de tests/test_query_cost.py no puede: la forma real del plan que
devuelve psycopg2 para EXPLAIN (FORMAT JSON), que EXPLAIN no ejecuta la consulta (ni una función con
efectos) y que el rechazo no deja la conexión del pool en mal estado.
"""

import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from app.config import settings
from app.core import db
from app.core.db import QueryExecutionError, QueryTooExpensiveError, execute_select

ENABLED = os.getenv("POSTGRES_INTEGRATION") == "1"
URL = os.getenv("POSTGRES_TEST_URL", "postgresql://postgres:postgres@127.0.0.1:5432/postgres")

pytestmark = pytest.mark.skipif(not ENABLED, reason="necesita PostgreSQL: POSTGRES_INTEGRATION=1")


@pytest.fixture
def pg(monkeypatch):
    """Una tabla de 10.000 filas con estadísticas y un motor de una sola conexión."""
    suffix = uuid.uuid4().hex[:8]
    names = {"tbl": f"cost_tbl_{suffix}", "log": f"cost_log_{suffix}", "fn": f"cost_fn_{suffix}"}
    admin = create_engine(URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f"CREATE TABLE {names['tbl']} AS SELECT g AS id FROM generate_series(1, 10000) g"))
        c.execute(text(f"ANALYZE {names['tbl']}"))
        c.execute(text(f"CREATE TABLE {names['log']} (id int)"))
        c.execute(text(
            f"CREATE FUNCTION {names['fn']}() RETURNS int LANGUAGE sql VOLATILE AS "
            f"$$ INSERT INTO {names['log']} VALUES (1) RETURNING 1 $$"
        ))
    engine = create_engine(URL, pool_size=1, max_overflow=0)
    monkeypatch.setattr(db, "_engine", engine)
    monkeypatch.setattr(settings, "target_dialect", "postgres")
    monkeypatch.setattr(settings, "query_timeout_seconds", 2)
    yield names
    engine.dispose()
    with admin.connect() as c:
        c.execute(text(f"DROP FUNCTION IF EXISTS {names['fn']}()"))
        c.execute(text(f"DROP TABLE IF EXISTS {names['log']}"))
        c.execute(text(f"DROP TABLE IF EXISTS {names['tbl']}"))
    admin.dispose()


def _costo_real(tabla_sql):
    with db._engine.connect() as conn:
        return db._plan_total_cost(conn.execute(text("EXPLAIN (FORMAT JSON) " + tabla_sql)).scalar())


def test_el_plan_real_se_lee(pg):
    assert _costo_real(f"SELECT id FROM {pg['tbl']}") > 0


def test_una_consulta_barata_se_ejecuta(pg, monkeypatch):
    monkeypatch.setattr(settings, "max_query_cost", 1_000_000)
    assert execute_select(f"SELECT count(*) AS n FROM {pg['tbl']}") == [{"n": 10000}]


def test_un_producto_cartesiano_se_rechaza_sin_ejecutarlo(pg, monkeypatch):
    sql = f"SELECT count(*) AS n FROM {pg['tbl']} a, {pg['tbl']} b"
    costo = _costo_real(sql)
    monkeypatch.setattr(settings, "max_query_cost", costo / 10)
    with pytest.raises(QueryTooExpensiveError) as info:
        execute_select(sql)
    assert info.value.estimated_cost == pytest.approx(costo)


def test_explain_no_ejecuta_la_consulta(pg, monkeypatch):
    # Si EXPLAIN la ejecutara, la función intentaría escribir y la transacción de solo lectura
    # daría error; se rechaza por costo, sin error de solo lectura y sin filas escritas.
    monkeypatch.setattr(settings, "max_query_cost", 0.001)
    with pytest.raises(QueryTooExpensiveError):
        execute_select(f"SELECT {pg['fn']}() FROM {pg['tbl']}")
    with db._engine.connect() as conn:
        assert conn.execute(text(f"SELECT count(*) FROM {pg['log']}")).scalar() == 0


def test_un_error_de_sql_en_explain_sigue_siendo_error_de_ejecucion(pg, monkeypatch):
    monkeypatch.setattr(settings, "max_query_cost", 1_000_000)
    with pytest.raises(QueryExecutionError, match="no_existe"):
        execute_select(f"SELECT no_existe FROM {pg['tbl']}")


def test_tras_un_rechazo_la_conexion_del_pool_sigue_sana(pg, monkeypatch):
    monkeypatch.setattr(settings, "max_query_cost", 0.001)
    with pytest.raises(QueryTooExpensiveError):
        execute_select(f"SELECT id FROM {pg['tbl']}")
    monkeypatch.setattr(settings, "max_query_cost", 0)
    assert execute_select("SELECT 1 AS x") == [{"x": 1}]
    with db._engine.begin() as conn:  # misma conexión (pool de 1): no quedó en solo lectura
        assert conn.execute(text("SHOW transaction_read_only")).scalar() == "off"
