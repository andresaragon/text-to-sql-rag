"""Pruebas del statement_timeout de la búsqueda de esquema (retrieval)."""

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.config import settings
from app.core.db import QueryTimeoutError
from app.core.retrieval import retrieve_relevant_schema
from app.main import app


@pytest.fixture(autouse=True)
def reset_retrieval_cache():
    retrieve_relevant_schema.cache_clear()
    yield
    retrieve_relevant_schema.cache_clear()


def _operational_error(pgcode):
    return OperationalError("SELECT ...", {}, MagicMock(pgcode=pgcode))


def _mock_engine_conn(mock_engine):
    mock_conn = MagicMock()
    mock_engine.connect.return_value.__enter__.return_value = mock_conn
    mock_conn.execute.return_value.mappings.return_value.all.return_value = [
        {
            "object_name": "invoices",
            "object_type": "table",
            "description": "Tabla de facturas",
            "distance": 0.3,
        }
    ]
    return mock_conn


def test_retrieval_sets_local_statement_timeout_before_the_search(monkeypatch):
    monkeypatch.setattr(settings, "retrieval_timeout_seconds", 2.5)
    with patch("app.core.retrieval.embed_text", return_value=[0.05] * 384), patch(
        "app.core.retrieval._engine"
    ) as mock_engine:
        mock_conn = _mock_engine_conn(mock_engine)

        retrieve_relevant_schema("pregunta")

    # Una sola conexión: SET LOCAL y la búsqueda van en la misma transacción.
    assert mock_engine.connect.call_count == 1

    calls = mock_conn.execute.call_args_list
    assert len(calls) == 2
    set_stmt, set_params = calls[0][0]
    assert str(set_stmt) == "SET LOCAL statement_timeout = :timeout_ms"
    assert set_params == {"timeout_ms": 2500}
    assert "schema_embeddings" in str(calls[1][0][0])


def test_statement_timeout_becomes_query_timeout_error():
    with patch("app.core.retrieval.embed_text", return_value=[0.05] * 384), patch(
        "app.core.retrieval._engine"
    ) as mock_engine:
        mock_conn = _mock_engine_conn(mock_engine)
        mock_conn.execute.side_effect = [None, _operational_error("57014")]

        with pytest.raises(QueryTimeoutError) as excinfo:
            retrieve_relevant_schema("pregunta")

    assert isinstance(excinfo.value.__cause__, OperationalError)


def test_other_operational_errors_are_not_reported_as_timeouts():
    with patch("app.core.retrieval.embed_text", return_value=[0.05] * 384), patch(
        "app.core.retrieval._engine"
    ) as mock_engine:
        mock_conn = _mock_engine_conn(mock_engine)
        mock_conn.execute.side_effect = [None, _operational_error("08006")]

        with pytest.raises(OperationalError):
            retrieve_relevant_schema("pregunta")


def test_timeout_is_not_cached():
    """Un timeout no debe quedar en la caché: la siguiente llamada vuelve a buscar."""
    with patch("app.core.retrieval.embed_text", return_value=[0.05] * 384), patch(
        "app.core.retrieval._engine"
    ) as mock_engine:
        mock_conn = _mock_engine_conn(mock_engine)
        rows = mock_conn.execute.return_value
        mock_conn.execute.side_effect = [None, _operational_error("57014"), None, rows]

        with pytest.raises(QueryTimeoutError):
            retrieve_relevant_schema("pregunta")
        result = retrieve_relevant_schema("pregunta")

    assert result.best_distance == pytest.approx(0.3)


@pytest.mark.parametrize(
    ("error", "status_code", "detail"),
    [
        (QueryTimeoutError("La búsqueda de esquema tardó demasiado"), 504, "tardó demasiado"),
        (_operational_error("08006"), 503, "Base de datos no disponible."),
    ],
)
def test_query_endpoint_maps_retrieval_errors(error, status_code, detail):
    client = TestClient(app)
    with patch("app.api.routes.retrieve_relevant_schema", side_effect=error), patch(
        "app.api.routes.generate_sql"
    ) as mock_generate:
        response = client.post("/query", json={"question": "consulta"})

    assert response.status_code == status_code
    assert detail in response.json()["detail"]
    mock_generate.assert_not_called()
