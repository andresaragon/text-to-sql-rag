"""
Solo lectura contra un PostgreSQL real. Solo con POSTGRES_INTEGRATION=1 (la CI levanta un
servicio de PostgreSQL; en local, apunta POSTGRES_TEST_URL a una base desechable).

Comprueba lo que el cortafuegos del AST no puede garantizar: que la base rechaza cualquier
escritura que llegue a execute_select, también la de una función propia, y que el modo de solo
lectura no se queda puesto en la conexión del pool.
"""

import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from app.config import settings
from app.core import db
from app.core.db import QueryExecutionError, QueryTimeoutError, execute_select

ENABLED = os.getenv("POSTGRES_INTEGRATION") == "1"
URL = os.getenv("POSTGRES_TEST_URL", "postgresql://postgres:postgres@127.0.0.1:5432/postgres")

pytestmark = pytest.mark.skipif(not ENABLED, reason="necesita PostgreSQL: POSTGRES_INTEGRATION=1")


@pytest.fixture
def pg(monkeypatch):
    """Objetos con nombre único y un motor de un solo hilo del pool, para que se reutilice la conexión."""
    suffix = uuid.uuid4().hex[:8]
    names = {"seq": f"ro_seq_{suffix}", "tbl": f"ro_tbl_{suffix}", "fn": f"ro_fn_{suffix}"}
    admin = create_engine(URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f"CREATE SEQUENCE {names['seq']}"))
        c.execute(text(f"CREATE TABLE {names['tbl']} (id int)"))
        c.execute(text(f"INSERT INTO {names['tbl']} VALUES (1)"))
        c.execute(text(
            f"CREATE FUNCTION {names['fn']}() RETURNS int LANGUAGE sql VOLATILE AS "
            f"$$ INSERT INTO {names['tbl']} VALUES (99) RETURNING 1 $$"
        ))
    engine = create_engine(URL, pool_size=1, max_overflow=0)
    monkeypatch.setattr(db, "_engine", engine)
    monkeypatch.setattr(settings, "target_dialect", "postgres")
    monkeypatch.setattr(settings, "query_timeout_seconds", 1)
    yield names
    engine.dispose()
    with admin.connect() as c:
        c.execute(text(f"DROP FUNCTION IF EXISTS {names['fn']}()"))
        c.execute(text(f"DROP TABLE IF EXISTS {names['tbl']}"))
        c.execute(text(f"DROP SEQUENCE IF EXISTS {names['seq']}"))
    admin.dispose()


def test_una_lectura_normal_sigue_funcionando(pg):
    assert execute_select(f"SELECT id FROM {pg['tbl']}") == [{"id": 1}]


@pytest.mark.parametrize("llamada", ["nextval('{seq}')", "setval('{seq}', 5)"])
def test_las_funciones_de_secuencia_las_rechaza_la_base(pg, llamada):
    with pytest.raises(QueryExecutionError, match="read-only"):
        execute_select("SELECT " + llamada.format(seq=pg["seq"]))


def test_una_funcion_propia_con_escrituras_la_rechaza_la_base(pg):
    with pytest.raises(QueryExecutionError, match="read-only"):
        execute_select(f"SELECT {pg['fn']}()")
    # y no dejó la fila a medias
    assert execute_select(f"SELECT count(*) AS n FROM {pg['tbl']}") == [{"n": 1}]


def test_las_lecturas_de_estado_de_sesion_siguen_permitidas(pg):
    execute_select("SELECT 1 AS x")
    assert execute_select("SELECT current_setting('transaction_read_only') AS ro") == [{"ro": "on"}]


def test_el_solo_lectura_no_se_queda_en_la_conexion_del_pool(pg):
    execute_select("SELECT 1 AS x")  # misma conexión (pool de 1) que usa lo siguiente
    with db._engine.begin() as conn:
        assert conn.execute(text("SHOW transaction_read_only")).scalar() == "off"
        conn.execute(text(f"INSERT INTO {pg['tbl']} VALUES (2)"))  # una escritura normal funciona
    assert execute_select(f"SELECT count(*) AS n FROM {pg['tbl']}") == [{"n": 2}]


def test_el_timeout_de_la_consulta_sigue_funcionando(pg):
    with pytest.raises(QueryTimeoutError):
        execute_select("SELECT pg_sleep(3)")
