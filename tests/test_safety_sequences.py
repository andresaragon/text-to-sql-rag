"""
Funciones de estado de secuencias en el cortafuegos (app/core/safety.py).

nextval, setval, lastval y currval leen o cambian el estado de una secuencia: no son de solo
lectura, así que se bloquean igual que el resto de funciones de sistema, en cualquier posición
de la consulta y con cualquier escritura del nombre.
"""

import pytest

from app.core.safety import DangerousFunctionError, validate_and_prepare

REJECT = [
    "SELECT nextval('s')",
    "SELECT NEXTVAL('s')",
    "SELECT NextVal('s'::regclass)",
    "SELECT pg_catalog.nextval('s')",
    'SELECT "nextval"(\'s\')',
    "SELECT setval('s', 1)",
    "SELECT setval('s', 1, false)",
    "SELECT lastval()",
    "SELECT currval('s')",
    "SELECT * FROM nextval('s')",
    "SELECT id FROM customers WHERE id = nextval('s')",
    "SELECT id FROM customers ORDER BY setval('s', 1)",
    "SELECT (SELECT nextval('s'))",
    "WITH a AS (SELECT nextval('s')) SELECT * FROM a",
    "SELECT 1 UNION SELECT nextval('s')",
    "SELECT COALESCE(nextval('s'), 0)",
    "SELECT id FROM customers GROUP BY id HAVING setval('s', 1) > 0",
]

ACCEPT = [
    "SELECT id FROM customers",
    "SELECT 'nextval' AS f FROM customers",  # el texto «nextval» no es una llamada
    "SELECT count(*) FROM payments",
    "SELECT * FROM generate_series(1, 3)",
]


@pytest.mark.parametrize("sql", REJECT)
def test_funciones_de_secuencia_se_rechazan(sql):
    with pytest.raises(DangerousFunctionError):
        validate_and_prepare(sql, max_rows=100, dialect="postgres")


@pytest.mark.parametrize("sql", REJECT)
def test_tambien_con_la_politica_allowlist(sql, monkeypatch):
    monkeypatch.setenv("FUNCTION_POLICY", "allowlist")
    with pytest.raises(DangerousFunctionError):
        validate_and_prepare(sql, max_rows=100, dialect="postgres")


@pytest.mark.parametrize("sql", ACCEPT)
def test_consultas_normales_siguen_pasando(sql):
    assert validate_and_prepare(sql, max_rows=100, dialect="postgres")
