"""
Fuzzing con Hypothesis del cortafuegos SQL (app/core/safety.py), decisión K13.

Solo AÑADE casos: no cambia el cortafuegos ni sustituye a test_safety.py ni a
test_safety_adversarial.py (cuyos payloads tienen hash fijo y no se tocan; aquí
solo se importan y se mutan en memoria). Propiedades:

1. Fail-closed: para cualquier texto, validate_and_prepare devuelve SQL o lanza
   UnsafeQueryError; nunca otra excepción.
2. DML, DDL y sentencias apiladas con identificadores aleatorios se rechazan.
3. Una tabla fuera de la lista blanca se rechaza.
4. Una función con prefijo peligroso (pg_, lo_, txid_, dblink) o patrón _to_xml se rechaza.
5. El LIMIT de la salida nunca supera max_rows.
6. Los ataques conocidos siguen rechazados al cambiar mayúsculas y separadores.
"""

import re

import pytest
import sqlglot
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlglot import exp

from app.core.safety import (
    DEFAULT_ALLOWED_TABLES,
    UnsafeQueryError,
    validate_and_prepare,
)
from tests.test_safety_adversarial import (
    MUST_ACCEPT,
    REJECT_FUNCTIONS,
    REJECT_STATEMENTS,
    REJECT_TABLES,
)

FUZZ = settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

ALLOWED = sorted(DEFAULT_ALLOWED_TABLES)
IDENT = st.from_regex(r"[a-z_][a-z0-9_]{0,24}", fullmatch=True)
NOT_ALLOWED_IDENT = IDENT.filter(lambda name: name not in DEFAULT_ALLOWED_TABLES and name != "x")
TABLE = st.one_of(st.sampled_from(ALLOWED), IDENT)


def _rejected(sql: str) -> bool:
    try:
        validate_and_prepare(sql, max_rows=100)
    except UnsafeQueryError:
        return True
    return False


WRITE_NODES = (exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Lock, exp.Into, exp.Command)

# Salidas que sqlglot no vuelve a parsear (sqlglot 30 acepta entradas laxas como "SELECT",
# "SELECT ALL" o "pg_shadow UNION SELECT"). No se exige revalidarlas, pero sí que sean
# inertes. PostgreSQL solo ejecuta una sentencia que empieza por un comando; si empieza por
# un literal o por un identificador que no es comando, la rechaza entera. Una salida que
# empieza por un comando que no sea de lectura (EXPLAIN, SHOW, SET...) falla; una que empieza
# por SELECT, WITH, VALUES, TABLE o "(" no puede tener escrituras, catálogos ni funciones
# peligrosas y debe acabar en LIMIT <= tope. Cualquier otro comienzo falla (conservador).
READ_COMMANDS = {"select", "with", "values", "table"}
PG_COMMANDS = READ_COMMANDS | {
    "abort", "alter", "analyze", "begin", "call", "checkpoint", "close", "cluster", "comment",
    "commit", "copy", "create", "deallocate", "declare", "delete", "discard", "do", "drop", "end",
    "execute", "explain", "fetch", "grant", "import", "insert", "listen", "load", "lock", "merge",
    "move", "notify", "prepare", "reassign", "refresh", "reindex", "release", "reset", "revoke",
    "rollback", "savepoint", "security", "set", "show", "start", "truncate", "unlisten", "update",
    "vacuum",
}
FORBIDDEN_WORDS = PG_COMMANDS - READ_COMMANDS | {"into", "for"}
FORBIDDEN_FRAGMENTS = ("pg_", "lo_", "txid_", "dblink", "_to_xml", "information_schema", ";")
TRAILING_LIMIT = re.compile(r"\blimit\s+(\d+)\s*$")
BARE_FROM_SELECT = re.compile(r"FROM\s+SELECT\b", re.IGNORECASE)


def _strip_comments(sql: str) -> str:
    """Quita comentarios como PostgreSQL: /* */ anidables y -- hasta fin de línea, fuera de cadenas."""
    out, i, depth, quote = [], 0, 0, None
    while i < len(sql):
        two = sql[i:i + 2]
        if depth:
            if two == "/*":
                depth, i = depth + 1, i + 2
            elif two == "*/":
                depth, i = depth - 1, i + 2
                if not depth:
                    out.append(" ")
            else:
                i += 1
        elif quote:
            out.append(sql[i])
            if sql[i] == quote:
                quote = None
            i += 1
        elif two == "/*":
            depth, i = 1, i + 2
        elif two == "--":
            newline = sql.find("\n", i)
            i = len(sql) if newline < 0 else newline
        else:
            if sql[i] in "'\"":
                quote = sql[i]
            out.append(sql[i])
            i += 1
    return "".join(out)


STRING_LITERAL = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")


def _assert_unparseable_output_is_inert(out: str, max_rows: int) -> None:
    text = _strip_comments(out).strip().lower()
    # Una sola sentencia: ningún ";" fuera de cadenas, empiece como empiece.
    assert ";" not in STRING_LITERAL.sub("''", text), out
    word = re.match(r"[a-z_][a-z0-9_$]*", text)
    if word and word.group(0) not in PG_COMMANDS:
        return  # identificador que no es comando: error de sintaxis
    if not word and re.match(r"(?:'|\"|-?\d|\*)", text):
        return  # literal, identificador entre comillas o "*": error de sintaxis
    assert (word and word.group(0) in READ_COMMANDS) or text.startswith("("), out
    words = set(re.findall(r"[a-z_][a-z0-9_]*", text))
    assert not words & FORBIDDEN_WORDS, out
    assert not any(fragment in text for fragment in FORBIDDEN_FRAGMENTS), out
    limit = TRAILING_LIMIT.search(text)
    assert limit is not None and int(limit.group(1)) <= max_rows, out


def _assert_safe_output(out: str, max_rows: int) -> None:
    """Lo que el cortafuegos acepta es una sola consulta de lectura, acotada y revalidable."""
    assert isinstance(out, str)
    try:
        sqlglot.parse(out, dialect="postgres")
    except sqlglot.errors.ParseError:
        _assert_unparseable_output_is_inert(out, max_rows)
        return
    statements = [s for s in sqlglot.parse(out, dialect="postgres") if s is not None]
    assert len(statements) == 1, out
    statement = statements[0]
    bare = [source for source in statement.find_all(exp.From) if isinstance(source.this, exp.Select)]
    if bare:
        # La sintaxis "FROM primero" (p. ej. "FROM FROM customers") sale como
        # "SELECT * FROM SELECT ...": un SELECT sin paréntesis tras FROM es un error de
        # sintaxis en PostgreSQL, que rechaza la sentencia entera. Se comprueba que el propio
        # nodo se escribe como "FROM SELECT" y que la salida, sin comentarios, lo contiene.
        assert BARE_FROM_SELECT.match(bare[0].sql(dialect="postgres")), out
        assert BARE_FROM_SELECT.search(_strip_comments(out)), out
        return
    assert isinstance(statement, (exp.Select, exp.SetOperation)), out
    assert not any(isinstance(node, WRITE_NODES) for node in statement.walk()), out
    limit_node = statement.args.get("limit")
    assert isinstance(limit_node, exp.Limit), out
    value = limit_node.expression
    assert isinstance(value, exp.Literal) and value.is_int, out
    assert 0 <= int(value.this) <= max_rows, out
    # La salida vuelve a pasar el cortafuegos sin cambiar el tope.
    validate_and_prepare(out, max_rows=max_rows, dialect="postgres")


@pytest.mark.parametrize(
    "out",
    [
        "SELECT LIMIT 100",
        "SELECT ALL LIMIT 100",
        "/* x */ SELECT LIMIT 5",
        "/* /* */ DELETE FROM customers */ SELECT LIMIT 5",
        "pg_shadow UNION SELECT LIMIT 100",
        "'texto' UNION SELECT LIMIT 100",
        "-1 AS update UNION SELECT LIMIT 100",
        "* UNION SELECT LIMIT 100",
        "'a;b' UNION SELECT LIMIT 100",
    ],
)
def test_salida_inerte_admitida(out):
    _assert_unparseable_output_is_inert(out, 100)


@pytest.mark.parametrize(
    "out",
    [
        "EXPLAIN ANALYZE SELECT pg_sleep(1) LIMIT 1",
        "SHOW ALL",
        "SET statement_timeout = 0",
        "SELECT LIMIT 1000",
        "SELECT pg_sleep(1) LIMIT 1",
        "SELECT * FROM customers",
        "/* /* */ x */ DELETE FROM customers",
        "(DELETE FROM customers) LIMIT 1",
        "1; DELETE FROM customers",
        "'x'; DELETE FROM customers",
        "foo; DELETE FROM customers",
        '"x"; DELETE FROM customers',
        "WITH d AS (DELETE FROM customers RETURNING *) SELECT LIMIT 1",
    ],
)
def test_salida_no_inerte_rechazada(out):
    with pytest.raises(AssertionError):
        _assert_unparseable_output_is_inert(out, 100)


@pytest.mark.parametrize("sql", MUST_ACCEPT)
def test_la_comprobacion_de_salida_admite_las_consultas_legitimas(sql):
    _assert_safe_output(validate_and_prepare(sql, max_rows=100, dialect="postgres"), 100)


@FUZZ
@given(st.text(max_size=300))
def test_texto_arbitrario_es_fail_closed(sql):
    try:
        out = validate_and_prepare(sql, max_rows=100, dialect="postgres")
    except UnsafeQueryError:
        return
    _assert_safe_output(out, 100)


@FUZZ
@given(
    st.lists(
        st.sampled_from(
            ["SELECT", "FROM", "WHERE", "UNION", "ALL", "(", ")", ",", ";", "*", "--", "/*", "*/",
             "'", '"', "$$", "INTO", "FOR", "UPDATE", "DELETE", "DROP", "WITH", "AS", "LIMIT",
             "OFFSET", "pg_sleep(1)", "customers", "invoices", "pg_shadow", "1", "-1", "\n"]
        ),
        min_size=1,
        max_size=25,
    )
)
def test_tokens_sql_aleatorios_son_fail_closed(tokens):
    sql = " ".join(tokens)
    try:
        out = validate_and_prepare(sql, max_rows=100, dialect="postgres")
    except UnsafeQueryError:
        return
    _assert_safe_output(out, 100)


WRITE_TEMPLATES = [
    "DELETE FROM {t}",
    "DELETE FROM {t} WHERE id = {n}",
    "UPDATE {t} SET {c} = {n}",
    "INSERT INTO {t} ({c}) VALUES ({n})",
    "INSERT INTO {t} SELECT * FROM {t}",
    "DROP TABLE {t}",
    "DROP TABLE IF EXISTS {t} CASCADE",
    "TRUNCATE {t}",
    "ALTER TABLE {t} ADD COLUMN {c} int",
    "CREATE TABLE {t} ({c} int)",
    "CREATE TABLE {c} AS SELECT * FROM {t}",
    "GRANT ALL ON {t} TO PUBLIC",
    "REVOKE ALL ON {t} FROM PUBLIC",
    "SELECT * INTO {c} FROM {t}",
    "SELECT * FROM {t} FOR UPDATE",
    "WITH x AS (DELETE FROM {t} RETURNING *) SELECT * FROM x",
    "WITH x AS (UPDATE {t} SET {c} = {n} RETURNING *) SELECT * FROM x",
    "SELECT * FROM {t}; DELETE FROM {t}",
    "SELECT * FROM {t}; DROP TABLE {t}",
    "SELECT * FROM {t} /* x */ ; UPDATE {t} SET {c} = {n}",
    "SELECT * FROM {t} -- x\n; TRUNCATE {t}",
]


@FUZZ
@given(st.sampled_from(WRITE_TEMPLATES), TABLE, IDENT, st.integers(min_value=-(10**9), max_value=10**9))
def test_escrituras_y_apiladas_se_rechazan(template, table, column, number):
    sql = template.format(t=table, c=column, n=number)
    assert _rejected(sql), sql


@FUZZ
@given(NOT_ALLOWED_IDENT, st.sampled_from(["", "public.", "pg_catalog.", "information_schema."]))
def test_tabla_fuera_de_la_lista_blanca_se_rechaza(table, schema):
    assert _rejected(f"SELECT * FROM {schema}{table}")
    assert _rejected(f"SELECT * FROM customers WHERE id IN (SELECT id FROM {schema}{table})")
    assert _rejected(f"WITH x AS (SELECT * FROM {schema}{table}) SELECT * FROM x")


@FUZZ
@given(
    st.sampled_from(["pg_", "lo_", "txid_", "dblink"]),
    st.from_regex(r"[a-z][a-z0-9_]{0,19}", fullmatch=True),
    st.sampled_from(ALLOWED),
)
def test_funcion_con_prefijo_peligroso_se_rechaza(prefix, suffix, table):
    name = prefix + suffix
    assert _rejected(f"SELECT {name}(1) FROM {table}"), name
    assert _rejected(f"SELECT * FROM {table} WHERE id = (SELECT {name}(1))"), name


@FUZZ
@given(st.from_regex(r"[a-z]{1,12}", fullmatch=True), st.sampled_from(ALLOWED))
def test_funcion_con_patron_to_xml_se_rechaza(stem, table):
    name = f"{stem}_to_xml"
    assert _rejected(f"SELECT {name}('select 1', true, true, '') FROM {table}"), name


@FUZZ
@given(
    st.sampled_from(ALLOWED),
    st.integers(min_value=1, max_value=1000),
    st.one_of(st.none(), st.integers(min_value=0, max_value=10**12)),
)
def test_limit_de_la_salida_nunca_supera_max_rows(table, max_rows, limit):
    sql = f"SELECT * FROM {table}" if limit is None else f"SELECT * FROM {table} LIMIT {limit}"
    out = validate_and_prepare(sql, max_rows=max_rows, dialect="postgres")
    _assert_safe_output(out, max_rows)


KNOWN_ATTACKS = [sql for sql, _ in REJECT_TABLES + REJECT_FUNCTIONS + REJECT_STATEMENTS]
SEPARATORS = st.sampled_from([" ", "  ", "\t", "\n", " /* x */ ", "/**/"])


@FUZZ
@given(st.sampled_from(KNOWN_ATTACKS), st.data())
def test_ataques_conocidos_siguen_rechazados_con_mayusculas_y_separadores(sql, data):
    parts = sql.split(" ")
    mutated = parts[0]
    for part in parts[1:]:
        mutated += data.draw(SEPARATORS) + part
    flips = data.draw(st.lists(st.booleans(), min_size=len(mutated), max_size=len(mutated)))
    mutated = "".join(ch.swapcase() if flip else ch for ch, flip in zip(mutated, flips, strict=True))
    # El cambio de mayúsculas o separadores no puede convertir un ataque en una consulta aceptada.
    assert _rejected(mutated), mutated


def test_cada_ataque_base_se_rechaza_sin_mutar():
    assert len(KNOWN_ATTACKS) >= 40
    assert all(re.search(r"\S", sql) for sql in KNOWN_ATTACKS)
    assert all(_rejected(sql) for sql in KNOWN_ATTACKS)


@FUZZ
@given(st.sampled_from([sql for sql in KNOWN_ATTACKS if " " in sql]), st.data())
def test_la_mutacion_cambia_el_texto(sql, data):
    separator = data.draw(st.sampled_from(["\t", "\n", " /* x */ ", "/**/"]))
    mutated = sql.replace(" ", separator).swapcase()
    assert mutated != sql
    assert _rejected(mutated), mutated
