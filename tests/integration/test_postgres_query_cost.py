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
from app.core.safety import validate_and_prepare

ENABLED = os.getenv("POSTGRES_INTEGRATION") == "1"
URL = os.getenv("POSTGRES_TEST_URL", "postgresql://postgres:postgres@127.0.0.1:5432/postgres")

pytestmark = pytest.mark.skipif(not ENABLED, reason="necesita PostgreSQL: POSTGRES_INTEGRATION=1")


@pytest.fixture
def pg(monkeypatch):
    """Una tabla de 10.000 filas con estadísticas y un motor de una sola conexión."""
    suffix = uuid.uuid4().hex[:8]
    names = {"tbl": f"cost_tbl_{suffix}", "fn": f"cost_fn_{suffix}"}
    admin = create_engine(URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f"CREATE TABLE {names['tbl']} AS SELECT g AS id FROM generate_series(1, 10000) g"))
        c.execute(text(f"ANALYZE {names['tbl']}"))
        # Si alguien la ejecuta, falla; no depende de la transacción ni del modo de solo lectura.
        c.execute(text(
            f"CREATE FUNCTION {names['fn']}() RETURNS int LANGUAGE plpgsql VOLATILE AS "
            f"$$ BEGIN RAISE EXCEPTION 'funcion_ejecutada'; END $$"
        ))
    engine = create_engine(URL, pool_size=1, max_overflow=0)
    monkeypatch.setattr(db, "_engine", engine)
    monkeypatch.setattr(settings, "target_dialect", "postgres")
    monkeypatch.setattr(settings, "query_timeout_seconds", 2)
    yield names
    engine.dispose()
    with admin.connect() as c:
        c.execute(text(f"DROP FUNCTION IF EXISTS {names['fn']}()"))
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
    # La función lanza 'funcion_ejecutada' si corre. Se rechaza por costo, sin ese error: el
    # EXPLAIN la planificó sin ejecutarla. (Con EXPLAIN ANALYZE esta prueba falla.)
    monkeypatch.setattr(settings, "max_query_cost", 0.001)
    with pytest.raises(QueryTooExpensiveError):
        execute_select(f"SELECT {pg['fn']}() FROM {pg['tbl']}")
    # Control: ejecutada de verdad, la función sí lanza su error.
    monkeypatch.setattr(settings, "max_query_cost", 0)
    with pytest.raises(QueryExecutionError, match="funcion_ejecutada"):
        execute_select(f"SELECT {pg['fn']}()")


def test_un_filtro_selectivo_no_evade_el_tope_por_el_limit(pg, monkeypatch):
    # El cortafuegos añade LIMIT; la raíz Limit prorratea y estima unos cientos para un cartesiano
    # que hay que recorrer entero (0 filas). Se mide el hijo del Limit, así que se rechaza.
    sql = validate_and_prepare(
        f"SELECT a.id FROM {pg['tbl']} a, {pg['tbl']} b WHERE a.id + b.id = -1",
        100, allowed_tables={pg["tbl"]},
    )
    assert "LIMIT 100" in sql
    with db._engine.connect() as conn:
        raiz = conn.execute(text("EXPLAIN (FORMAT JSON) " + sql)).scalar()[0]["Plan"]
    assert raiz["Node Type"] == "Limit" and raiz["Total Cost"] < 1000
    monkeypatch.setattr(settings, "max_query_cost", 1000)
    with pytest.raises(QueryTooExpensiveError) as info:
        execute_select(sql)
    assert info.value.estimated_cost > 1_000_000


def test_una_subconsulta_escalar_no_esconde_el_cartesiano(pg, monkeypatch):
    # Con una subconsulta escalar, PostgreSQL cuelga un InitPlan del Limit y lo lista primero.
    t = pg["tbl"]
    sql = validate_and_prepare(
        f"SELECT a.id, (SELECT max(id) FROM {t}) AS m FROM {t} a, {t} b WHERE a.id + b.id = -1",
        100, allowed_tables={t},
    )
    with db._engine.connect() as conn:
        raiz = conn.execute(text("EXPLAIN (FORMAT JSON) " + sql)).scalar()[0]["Plan"]
    assert raiz["Node Type"] == "Limit"
    assert raiz["Plans"][0]["Parent Relationship"] == "InitPlan"
    monkeypatch.setattr(settings, "max_query_cost", 1000)
    with pytest.raises(QueryTooExpensiveError) as info:
        execute_select(sql)
    assert info.value.estimated_cost > 1_000_000


@pytest.mark.parametrize("forma", [
    "SELECT * FROM (SELECT a.id FROM {t} a, {t} b WHERE a.id + b.id = -1 LIMIT 10) AS s WHERE s.id > 0",
    "WITH c AS MATERIALIZED (SELECT a.id FROM {t} a, {t} b WHERE a.id + b.id = -1 LIMIT 10) SELECT * FROM c",
    ("(SELECT a.id FROM {t} a, {t} b WHERE a.id + b.id = -1 LIMIT 10) UNION ALL "
     "(SELECT a.id FROM {t} a, {t} b WHERE a.id + b.id = -2 LIMIT 10)"),
])
def test_un_limit_interior_no_evade_el_tope(pg, monkeypatch, forma):
    sql = validate_and_prepare(forma.format(t=pg["tbl"]), 100, allowed_tables={pg["tbl"], "c", "s"})
    monkeypatch.setattr(settings, "max_query_cost", 1000)
    with pytest.raises(QueryTooExpensiveError) as info:
        execute_select(sql)
    assert info.value.estimated_cost > 1_000_000


def test_por_el_camino_real_una_lectura_con_filtro_pasa(pg, monkeypatch):
    sql = validate_and_prepare(f"SELECT id FROM {pg['tbl']} WHERE id = 5", 100, allowed_tables={pg["tbl"]})
    monkeypatch.setattr(settings, "max_query_cost", 1000)
    assert execute_select(sql) == [{"id": 5}]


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
