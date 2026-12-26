"""
Tope opcional del costo estimado (MAX_QUERY_COST) antes de ejecutar el SQL generado en Postgres.

Con el tope en 0 (por defecto) execute_select no cambia. Con un tope > 0 pide EXPLAIN (FORMAT JSON)
en la misma transacción de solo lectura, después del statement_timeout y antes de la consulta, y la
rechaza sin ejecutarla si el costo estimado lo supera. Contra un PostgreSQL real, en
tests/integration/test_postgres_query_cost.py.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.core.db import (
    QueryExecutionError,
    QueryTooExpensiveError,
    _plan_total_cost,
    execute_select,
)
from app.core.retrieval import RetrievedSchema


def _plan(cost):
    return [{"Plan": {"Node Type": "Seq Scan", "Startup Cost": 0.0, "Total Cost": cost}}]


def _motor_simulado(plan):
    """Motor falso que anota cada sentencia y responde al EXPLAIN con `plan`."""
    calls = []
    conn = MagicMock()
    conn.exec_driver_sql.side_effect = lambda sql, *a, **k: calls.append(("driver", str(sql)))
    filas = MagicMock()
    filas.mappings.return_value = [{"n": 1}]

    def execute(stmt, *a, **k):
        sql = str(stmt)
        calls.append(("execute", sql))
        if sql.startswith("EXPLAIN"):
            explain = MagicMock()
            explain.scalar.return_value = plan
            return explain
        return filas

    conn.execute.side_effect = execute
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = conn
    return engine, calls


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(settings, "target_dialect", "postgres")

    def con_tope(tope):
        monkeypatch.setattr(settings, "max_query_cost", tope)

    return con_tope


def test_con_el_tope_en_cero_no_se_pide_explain(postgres):
    postgres(0)
    engine, calls = _motor_simulado(_plan(1e9))
    with patch("app.core.db._engine", engine):
        assert execute_select("SELECT 1 AS n") == [{"n": 1}]
    assert not any(c[1].startswith("EXPLAIN") for c in calls), calls
    assert [c[0] for c in calls] == ["driver", "execute", "execute"]


def test_bajo_el_tope_explain_va_antes_de_la_consulta_y_en_la_misma_transaccion(postgres):
    postgres(1000)
    engine, calls = _motor_simulado(_plan(42.5))
    with patch("app.core.db._engine", engine):
        assert execute_select("SELECT 1 AS n") == [{"n": 1}]
    assert calls[0] == ("driver", "SET TRANSACTION READ ONLY")
    assert "statement_timeout" in calls[1][1]
    assert calls[2] == ("execute", "EXPLAIN (FORMAT JSON) SELECT 1 AS n")
    assert calls[3] == ("execute", "SELECT 1 AS n")
    engine.connect.assert_called_once()


def test_sobre_el_tope_se_rechaza_sin_ejecutar(postgres):
    postgres(1000)
    engine, calls = _motor_simulado(_plan(25000.0))
    with patch("app.core.db._engine", engine), pytest.raises(QueryTooExpensiveError) as info:
        execute_select("SELECT 1 AS n")
    assert ("execute", "SELECT 1 AS n") not in calls
    assert info.value.estimated_cost == 25000.0
    assert info.value.max_cost == 1000
    assert "25000" in str(info.value) and "1000" in str(info.value)


def test_un_costo_igual_al_tope_pasa(postgres):
    postgres(1000)
    engine, calls = _motor_simulado(_plan(1000))
    with patch("app.core.db._engine", engine):
        execute_select("SELECT 1 AS n")
    assert calls[-1] == ("execute", "SELECT 1 AS n")


def test_el_plan_en_texto_tambien_se_lee(postgres):
    postgres(1000)
    engine, _calls = _motor_simulado(json.dumps(_plan(5000)))
    with patch("app.core.db._engine", engine), pytest.raises(QueryTooExpensiveError):
        execute_select("SELECT 1 AS n")


@pytest.mark.parametrize(
    "plan",
    [None, [], [{}], [{"Plan": {}}], _plan("mucho"), _plan(None), _plan(True), _plan(float("nan")), "no es json"],
)
def test_un_plan_ilegible_rechaza_la_consulta(postgres, plan):
    postgres(1000)
    engine, calls = _motor_simulado(plan)
    with patch("app.core.db._engine", engine), pytest.raises(QueryExecutionError, match="estimar el costo"):
        execute_select("SELECT 1 AS n")
    assert ("execute", "SELECT 1 AS n") not in calls


def test_plan_total_cost_lee_el_nodo_raiz():
    assert _plan_total_cost(_plan(12)) == 12.0
    assert _plan_total_cost(json.dumps(_plan(3.25)).encode()) == 3.25


def test_bajo_un_limit_cuenta_el_hijo_y_no_el_prorrateo():
    # Forma real (PG 16): un producto cartesiano con un filtro selectivo estima 350 en el Limit
    # y 1,75 M en el nodo que tiene que recorrer entero.
    plan = [{"Plan": {"Node Type": "Limit", "Total Cost": 350.07,
                      "Plans": [{"Node Type": "Nested Loop", "Parent Relationship": "Outer",
                                 "Total Cost": 1750353.0}]}}]
    assert _plan_total_cost(plan) == 1750353.0


def test_un_initplan_bajo_el_limit_no_tapa_al_hijo_outer():
    # Forma real (PG 16) con una subconsulta escalar: el InitPlan va listado primero.
    plan = [{"Plan": {"Node Type": "Limit", "Total Cost": 539.08, "Plans": [
        {"Node Type": "Aggregate", "Parent Relationship": "InitPlan", "Total Cost": 189.01},
        {"Node Type": "Nested Loop", "Parent Relationship": "Outer", "Total Cost": 1750353.0},
    ]}}]
    assert _plan_total_cost(plan) == pytest.approx(1750353.0 + 189.01)


def test_un_limit_anidado_se_atraviesa_entero():
    interior = {"Node Type": "Nested Loop", "Parent Relationship": "Outer", "Total Cost": 1250353.0}
    medio = {"Node Type": "Limit", "Parent Relationship": "Outer", "Total Cost": 0.13, "Plans": [interior]}
    assert _plan_total_cost([{"Plan": {"Node Type": "Limit", "Total Cost": 0.13, "Plans": [medio]}}]) == 1250353.0


def test_un_limit_interior_no_rebaja_el_costo():
    # Forma real (PG 16): LIMIT propio en una subconsulta bajo un Subquery Scan.
    plan = [{"Plan": {"Node Type": "Limit", "Total Cost": 35.13, "Plans": [
        {"Node Type": "Subquery Scan", "Parent Relationship": "Outer", "Total Cost": 35.13, "Plans": [
            {"Node Type": "Limit", "Parent Relationship": "Subquery", "Total Cost": 35.01, "Plans": [
                {"Node Type": "Nested Loop", "Parent Relationship": "Outer", "Total Cost": 1750353.0},
            ]},
        ]},
    ]}}]
    assert _plan_total_cost(plan) == 1750353.0


def test_un_costo_ilegible_en_un_nodo_profundo_rechaza():
    plan = [{"Plan": {"Node Type": "Hash Join", "Total Cost": 10, "Plans": [
        {"Node Type": "Hash", "Total Cost": 5, "Plans": [{"Node Type": "Seq Scan", "Total Cost": None}]},
    ]}}]
    with pytest.raises(ValueError):
        _plan_total_cost(plan)


@pytest.mark.parametrize("hijos", [
    [{"Node Type": "Seq Scan", "Total Cost": 5}],  # sin Parent Relationship
    [{"Parent Relationship": "InitPlan", "Total Cost": 5}],  # sin Outer
    [{"Parent Relationship": "Outer", "Total Cost": 5}, {"Parent Relationship": "Outer", "Total Cost": 6}],
    [{"Parent Relationship": "Outer", "Total Cost": 5}, {"Parent Relationship": "InitPlan", "Total Cost": "x"}],
])
def test_un_limit_con_hijos_raros_rechaza(hijos):
    with pytest.raises(ValueError):
        _plan_total_cost([{"Plan": {"Node Type": "Limit", "Total Cost": 1, "Plans": hijos}}])


def test_un_limit_sin_hijos_se_lee_tal_cual():
    assert _plan_total_cost([{"Plan": {"Node Type": "Limit", "Total Cost": 7}}]) == 7.0


def test_un_limit_con_hijo_sin_costo_rechaza():
    with pytest.raises(ValueError):
        _plan_total_cost([{"Plan": {"Node Type": "Limit", "Total Cost": 1, "Plans": [{}]}}])


def test_oracle_no_pide_explain(monkeypatch):
    monkeypatch.setattr(settings, "target_dialect", "oracle")
    monkeypatch.setattr(settings, "max_query_cost", 1)
    conn = MagicMock()
    conn.execute.return_value.mappings.return_value = [{"N": 1}]
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = conn
    with patch("app.core.db._target_engine", return_value=engine):
        assert execute_select("SELECT 1 AS n FROM dual") == [{"n": 1}]
    sentencias = [str(c.args[0]) for c in conn.execute.call_args_list]
    assert not any(s.startswith("EXPLAIN") for s in sentencias), sentencias


def test_el_endpoint_responde_400_con_el_motivo():
    from app.main import app

    error = QueryTooExpensiveError(25000.0, 1000)
    with patch("app.api.routes.invalidate_if_reindexed"), \
         patch("app.api.routes.retrieve_relevant_schema",
               return_value=RetrievedSchema(context="", best_distance=0.1)), \
         patch("app.api.routes.generate_sql", return_value="SELECT 1"), \
         patch("app.api.routes.execute_select", side_effect=error):
        response = TestClient(app).post("/query", json={"question": "consulta"})
    assert response.status_code == 400
    assert "demasiado costosa" in response.json()["detail"]
