"""
execute_select abre la transacción de PostgreSQL en solo lectura (como ya hace con Oracle).

El cortafuegos del AST es una lista: no puede prever una función propia con escrituras ni una
función integrada que cambie estado (nextval, setval...). Con la transacción en solo lectura, es la
propia base de datos la que rechaza cualquier escritura. Aquí se comprueba el orden de las
sentencias con un motor simulado; contra un PostgreSQL real, en tests/integration.
"""

from unittest.mock import MagicMock, patch

from app.core.db import execute_select


def _motor_simulado():
    """Motor falso que anota, en orden, cada sentencia que recibe la conexión."""
    calls = []
    conn = MagicMock()
    conn.exec_driver_sql.side_effect = lambda sql, *a, **k: calls.append(("driver", str(sql)))
    result = MagicMock()
    result.mappings.return_value = [{"n": 1}]

    def execute(stmt, *a, **k):
        calls.append(("execute", str(stmt)))
        return result

    conn.execute.side_effect = execute
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = conn
    return engine, calls


def test_la_transaccion_se_abre_en_solo_lectura_antes_que_nada():
    engine, calls = _motor_simulado()
    with patch("app.core.db._engine", engine):
        assert execute_select("SELECT 1 AS n") == [{"n": 1}]
    assert calls[0] == ("driver", "SET TRANSACTION READ ONLY"), calls


def test_el_timeout_y_la_consulta_van_despues_y_en_la_misma_transaccion():
    engine, calls = _motor_simulado()
    with patch("app.core.db._engine", engine):
        execute_select("SELECT 1 AS n")
    assert [c[0] for c in calls] == ["driver", "execute", "execute"], calls
    assert "statement_timeout" in calls[1][1]
    assert calls[2][1] == "SELECT 1 AS n"
    engine.connect.assert_called_once()  # una sola conexión, una sola transacción


def test_si_no_se_puede_fijar_solo_lectura_la_consulta_no_se_ejecuta():
    engine, calls = _motor_simulado()
    conn = engine.connect.return_value.__enter__.return_value
    conn.exec_driver_sql.side_effect = RuntimeError("no se pudo fijar solo lectura")
    with patch("app.core.db._engine", engine):
        try:
            execute_select("SELECT 1 AS n")
        except RuntimeError:
            pass
    assert ("execute", "SELECT 1 AS n") not in calls
