"""
Alcance de los nombres de CTE en el cortafuegos (app/core/safety.py).

Un nombre de CTE solo oculta una tabla real donde el motor lo resuelve como CTE. Sin
RECURSIVE, el cuerpo de una CTE no se ve a sí mismo ni a las CTE posteriores de su WITH:
ahí el nombre es la tabla real. Antes, cualquier tabla con el nombre de una CTE se daba
por CTE, y `WITH pg_shadow AS (SELECT * FROM pg_shadow) SELECT * FROM pg_shadow` pasaba.
"""

import pytest

from app.core.safety import TableNotAllowedError, validate_and_prepare

REJECT = [
    ("WITH pg_shadow AS (SELECT * FROM pg_shadow) SELECT * FROM pg_shadow", "postgres"),
    ("WITH pg_authid AS (SELECT * FROM pg_authid) SELECT rolpassword FROM pg_authid", "postgres"),
    ("WITH c AS (SELECT * FROM c) SELECT * FROM c", "postgres"),
    ("WITH a AS (SELECT * FROM b), b AS (SELECT 1) SELECT * FROM a", "postgres"),
    ("WITH a AS (SELECT * FROM customers WHERE id IN (SELECT id FROM b)), b AS (SELECT 1 AS id) SELECT * FROM a",
     "postgres"),
    ("SELECT * FROM customers WHERE id IN (WITH s AS (SELECT * FROM s) SELECT 1 FROM s)", "postgres"),
    ("WITH x AS (SELECT 1) SELECT * FROM (WITH y AS (SELECT * FROM z), z AS (SELECT 1) SELECT * FROM y) t",
     "postgres"),
    ("WITH a AS (SELECT * FROM b), b AS (SELECT 1 FROM customers) SELECT * FROM a", "oracle"),
    # Entre comillas, el alias respeta mayúsculas: "PG_SHADOW" no es pg_shadow.
    ('WITH "PG_SHADOW" AS (SELECT 1) SELECT * FROM pg_shadow', "postgres"),
    ('WITH "Pg_Authid"(x) AS (SELECT 1) SELECT * FROM pg_authid', "postgres"),
    ('WITH pg_shadow AS (SELECT 1) SELECT * FROM "PG_SHADOW"', "postgres"),
    ('WITH "x" AS (SELECT 1) SELECT * FROM X', "oracle"),
]

ACCEPT = [
    ("WITH a AS (SELECT * FROM customers), b AS (SELECT * FROM a) SELECT * FROM b", "postgres"),
    ("WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r WHERE n < 3) SELECT * FROM r", "postgres"),
    ("WITH a AS (SELECT id FROM customers) SELECT * FROM a UNION SELECT * FROM a", "postgres"),
    ("SELECT * FROM (WITH c AS (SELECT * FROM invoices) SELECT * FROM c) t", "postgres"),
    ("WITH c AS (SELECT * FROM invoices) SELECT * FROM customers WHERE id IN (SELECT customer_id FROM c)",
     "postgres"),
    # El cuerpo lee la tabla real `customers`, que está permitida.
    ("WITH customers AS (SELECT * FROM customers) SELECT * FROM customers", "postgres"),
    ("WITH o AS (SELECT * FROM invoices) SELECT o.status FROM o", "oracle"),
    ("WITH r (n) AS (SELECT 1 FROM customers UNION ALL SELECT n + 1 FROM r WHERE n < 3) SELECT * FROM r",
     "oracle"),
    # Sin comillas el motor pliega mayúsculas: es la misma CTE.
    ("WITH Recent AS (SELECT * FROM invoices) SELECT * FROM RECENT", "postgres"),
    ('WITH "recent" AS (SELECT * FROM invoices) SELECT * FROM recent', "postgres"),
    ('WITH "Recent" AS (SELECT * FROM invoices) SELECT * FROM "Recent"', "postgres"),
    ("WITH o AS (SELECT * FROM invoices) SELECT * FROM O", "oracle"),
    ('WITH "O" AS (SELECT * FROM invoices) SELECT * FROM o', "oracle"),
]


@pytest.mark.parametrize("sql,dialect", REJECT)
def test_cte_no_oculta_tablas_fuera_de_su_alcance(sql, dialect):
    with pytest.raises(TableNotAllowedError):
        validate_and_prepare(sql, max_rows=100, dialect=dialect)


@pytest.mark.parametrize("sql,dialect", ACCEPT)
def test_cte_en_su_alcance_sigue_permitida(sql, dialect):
    out = validate_and_prepare(sql, max_rows=100, dialect=dialect)
    assert isinstance(out, str)
