"""
Forma de la consulta en el cortafuegos (app/core/safety.py): solo SELECT o UNION de consultas.

El fuzzing con Hypothesis (K13) encontró entradas laxas que sqlglot 25.24 y 30.18 aceptan y
que el cortafuegos dejaba pasar, emitiendo SQL que PostgreSQL rechaza o que no lee nada:
un SELECT sin columnas ("SELECT", "SELECT ALL"), un operando de UNION que no es una consulta
("pg_shadow UNION SELECT") y un SELECT sin paréntesis tras FROM ("FROM FROM customers").
Ninguna tenía efecto, pero rompen el contrato «solo SELECT/UNION»: se rechazan.
"""

import pytest

from app.core.safety import NonSelectQueryError, validate_and_prepare

REJECT = [
    # SELECT sin columnas
    ("SELECT", "postgres"),
    ("SELECT ALL", "postgres"),
    ("SELECT 1 UNION SELECT", "postgres"),
    ("SELECT 1 FROM customers WHERE id IN (SELECT)", "postgres"),
    ("SELECT", "oracle"),
    # ALL entre paréntesis o con alias (revisión de Codex, ronda 2)
    ("SELECT (ALL) FROM customers", "postgres"),
    ("SELECT id, (ALL) FROM customers", "postgres"),
    ("SELECT ((ALL)) FROM customers", "postgres"),
    ("SELECT (ALL) AS x FROM customers", "postgres"),
    # VALUES con una fila vacía, como operando o en cualquier otro sitio
    ("SELECT 1 UNION VALUES ()", "postgres"),
    ("SELECT 1 UNION (VALUES ())", "postgres"),
    ("SELECT 1 UNION (VALUES (1), ())", "postgres"),
    ("SELECT * FROM (VALUES ()) v", "postgres"),
    # Operando de UNION/INTERSECT/EXCEPT que no es una consulta
    ("pg_shadow UNION SELECT", "postgres"),
    ("pg_shadow UNION SELECT 1", "postgres"),
    ("customers UNION SELECT 1", "postgres"),
    ("'texto' UNION SELECT 1", "postgres"),
    ("1 UNION SELECT 1", "postgres"),
    ("customers INTERSECT SELECT 1", "postgres"),
    ("customers EXCEPT SELECT 1", "postgres"),
    ("SELECT * FROM customers WHERE id IN (pg_shadow UNION SELECT 1)", "postgres"),
    ("customers UNION SELECT id FROM customers", "oracle"),
    # SELECT sin paréntesis tras FROM
    ("FROM FROM customers", "postgres"),
    ("SELECT * FROM FROM customers", "postgres"),
]

ACCEPT = [
    ("SELECT 1", "postgres"),
    ("SELECT * FROM customers", "postgres"),
    ("SELECT DISTINCT name FROM customers", "postgres"),
    ('SELECT "all" FROM customers', "postgres"),  # una columna llamada all, entre comillas, sí es válida
    ("SELECT ALL name FROM customers", "postgres"),
    ("SELECT t.all FROM customers t", "postgres"),  # revisión de Codex: tras el punto, ALL es un nombre de columna válido
    ("SELECT t.id, t.all FROM customers t", "postgres"),
    ("SELECT id = ALL (SELECT 1) FROM customers", "postgres"),  # el cuantificador ALL no es una columna
    ("SELECT (id) FROM customers", "postgres"),
    ("SELECT id, generate_series(1, 2) FROM customers", "postgres"),
    ("SELECT * FROM customers LIMIT ALL", "postgres"),
    ("FROM customers", "postgres"),  # FROM primero: sqlglot lo escribe como SELECT * FROM customers
    ("FROM (SELECT 1)", "postgres"),
    ("SELECT 1 UNION SELECT 2", "postgres"),
    ("SELECT 1 UNION ALL SELECT 2 UNION SELECT 3", "postgres"),
    ("(SELECT 1) UNION (SELECT 2)", "postgres"),
    ("((SELECT 1)) UNION ((SELECT 2))", "postgres"),
    ("SELECT 1 UNION VALUES (2)", "postgres"),
    ("(SELECT id FROM customers ORDER BY id LIMIT 5) UNION (SELECT id FROM customers)", "postgres"),
    ("SELECT id FROM customers INTERSECT SELECT id FROM customers", "postgres"),
    ("SELECT id FROM customers EXCEPT SELECT id FROM customers", "postgres"),
    ("SELECT * FROM (SELECT 1 UNION SELECT 2) AS t", "postgres"),
    ("SELECT * FROM customers WHERE id IN (SELECT id FROM customers)", "postgres"),
    ("SELECT * FROM customers c JOIN (SELECT id FROM customers) s ON c.id = s.id", "postgres"),
    ("WITH a AS (SELECT 1 AS x) SELECT x FROM a UNION SELECT 2", "postgres"),
    ("SELECT id FROM customers UNION SELECT id FROM customers", "oracle"),
]


@pytest.mark.parametrize("sql,dialect", REJECT)
def test_forma_no_admitida_se_rechaza(sql, dialect):
    with pytest.raises(NonSelectQueryError):
        validate_and_prepare(sql, max_rows=100, dialect=dialect)


@pytest.mark.parametrize("sql,dialect", ACCEPT)
def test_consultas_validas_siguen_pasando(sql, dialect):
    out = validate_and_prepare(sql, max_rows=100, dialect=dialect)
    assert isinstance(out, str) and out
