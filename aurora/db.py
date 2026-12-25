"""Dados do condomínio em SQLite (var/aurora.db).

Aqui não há modelo nem sessão: só SQL. Quem chama informa o apartamento, e as
tools só têm um lugar de onde tirá-lo, o state da sessão (ver tools.py).
"""

import json
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from . import DADOS, VAR

CAMINHO = VAR / "aurora.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS apartamentos (
    numero  TEXT PRIMARY KEY,
    morador TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS areas (
    id   TEXT PRIMARY KEY,
    nome TEXT NOT NULL,
    taxa REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS reservas (
    codigo      TEXT PRIMARY KEY,
    apartamento TEXT NOT NULL REFERENCES apartamentos(numero),
    area        TEXT NOT NULL REFERENCES areas(id),
    data        TEXT NOT NULL,
    ativa       INTEGER NOT NULL DEFAULT 1 CHECK (ativa IN (0, 1))
);
-- Todo código que já existiu. A restauração não apaga esta tabela, então um
-- código não volta nem depois de reservas ser recriada.
CREATE TABLE IF NOT EXISTS codigos_emitidos (
    codigo TEXT PRIMARY KEY
);
-- Garantia 5: o banco recusa a segunda reserva ativa no instante da gravação.
CREATE UNIQUE INDEX IF NOT EXISTS uma_reserva_ativa_por_area_e_data
    ON reservas(area, data) WHERE ativa = 1;
CREATE TABLE IF NOT EXISTS visitantes (
    id          INTEGER PRIMARY KEY,
    apartamento TEXT NOT NULL REFERENCES apartamentos(numero),
    nome        TEXT NOT NULL,
    data        TEXT NOT NULL,
    UNIQUE (apartamento, nome, data)
);
"""


@contextmanager
def conectar() -> Iterator[sqlite3.Connection]:
    """Abre uma conexão em autocommit; quem precisa de transação usa BEGIN."""
    conexao = sqlite3.connect(CAMINHO, timeout=30, isolation_level=None)
    try:
        conexao.row_factory = sqlite3.Row
        conexao.execute("PRAGMA foreign_keys = ON")
        yield conexao
    finally:
        conexao.close()


@contextmanager
def transacao() -> Iterator[sqlite3.Connection]:
    """Transação de escrita: BEGIN IMMEDIATE pega a trava antes de ler."""
    with conectar() as conexao:
        conexao.execute("BEGIN IMMEDIATE")
        try:
            yield conexao
        except BaseException:
            conexao.execute("ROLLBACK")
            raise
        conexao.execute("COMMIT")


def _ler(arquivo: str) -> list[dict]:
    return json.loads((DADOS / arquivo).read_text(encoding="utf-8"))


def _registrar_codigos(conexao: sqlite3.Connection) -> None:
    """Garante que todo código presente em reservas conste como emitido."""
    conexao.execute(
        "INSERT OR IGNORE INTO codigos_emitidos SELECT codigo FROM reservas"
    )


def _carregar_iniciais(conexao: sqlite3.Connection) -> None:
    conexao.executemany(
        "INSERT INTO reservas (codigo, apartamento, area, data)"
        " VALUES (:codigo, :apartamento, :area, :data)",
        _ler("reservas.json"),
    )
    _registrar_codigos(conexao)
    conexao.executemany(
        "INSERT INTO visitantes (apartamento, nome, data)"
        " VALUES (:apartamento, :nome, :data)",
        _ler("visitantes.json"),
    )


def inicializar() -> None:
    """Cria o schema se faltar. Só um banco novo recebe os dados iniciais."""
    CAMINHO.parent.mkdir(parents=True, exist_ok=True)
    with conectar() as conexao:
        conexao.execute("PRAGMA journal_mode = WAL")
        conexao.executescript(SCHEMA)
    with transacao() as conexao:
        novo = not conexao.execute("SELECT 1 FROM apartamentos").fetchone()
        conexao.executemany(
            "INSERT OR IGNORE INTO apartamentos VALUES (:numero, :morador)",
            _ler("apartamentos.json"),
        )
        conexao.executemany(
            "INSERT OR IGNORE INTO areas VALUES (:id, :nome, :taxa)",
            _ler("areas.json"),
        )
        if novo:
            _carregar_iniciais(conexao)
        # Cobre bancos criados antes de codigos_emitidos existir.
        _registrar_codigos(conexao)


def restaurar() -> None:
    """Volta reservas e visitantes ao estado de dados/, numa transação só.

    codigos_emitidos fica de fora: um código já usado nunca é sorteado de novo.
    """
    inicializar()
    with transacao() as conexao:
        conexao.execute("DELETE FROM reservas")
        conexao.execute("DELETE FROM visitantes")
        _carregar_iniciais(conexao)


def apartamento_existe(numero: str) -> bool:
    with conectar() as conexao:
        linha = conexao.execute(
            "SELECT 1 FROM apartamentos WHERE numero = ?", (numero,)
        ).fetchone()
    return linha is not None


def areas() -> dict[str, dict]:
    with conectar() as conexao:
        linhas = conexao.execute("SELECT id, nome, taxa FROM areas").fetchall()
    return {linha["id"]: dict(linha) for linha in linhas}


def reservas_ativas(apartamento: str) -> list[dict]:
    with conectar() as conexao:
        linhas = conexao.execute(
            "SELECT codigo, area, data FROM reservas"
            " WHERE apartamento = ? AND ativa = 1 ORDER BY data, area",
            (apartamento,),
        ).fetchall()
    return [dict(linha) for linha in linhas]


def visitantes(apartamento: str) -> list[dict]:
    with conectar() as conexao:
        linhas = conexao.execute(
            "SELECT nome, data FROM visitantes"
            " WHERE apartamento = ? ORDER BY data, nome",
            (apartamento,),
        ).fetchall()
    return [dict(linha) for linha in linhas]


def _ocupada(conexao: sqlite3.Connection, area: str, data: str) -> bool:
    linha = conexao.execute(
        "SELECT 1 FROM reservas WHERE area = ? AND data = ? AND ativa = 1",
        (area, data),
    ).fetchone()
    return linha is not None


def data_ocupada(area: str, data: str) -> bool:
    with conectar() as conexao:
        return _ocupada(conexao, area, data)


def _codigo_novo(conexao: sqlite3.Connection) -> str:
    """Sorteia até não repetir nenhum código já emitido, e registra o novo.

    Roda dentro da transação do INSERT da reserva: ou os dois ficam, ou nenhum.
    """
    while True:
        codigo = f"RSV-{secrets.token_hex(4).upper()}"
        if not conexao.execute(
            "SELECT 1 FROM codigos_emitidos WHERE codigo = ?", (codigo,)
        ).fetchone():
            conexao.execute("INSERT INTO codigos_emitidos VALUES (?)", (codigo,))
            return codigo


def criar_reserva(apartamento: str, area: str, data: str) -> str | None:
    """Grava a reserva e devolve o código, ou None se a data está ocupada.

    Não há conferência prévia de agenda: o INSERT é tentado, e o índice único
    parcial decide quem venceu.
    """
    try:
        with transacao() as conexao:
            codigo = _codigo_novo(conexao)
            conexao.execute(
                "INSERT INTO reservas (codigo, apartamento, area, data)"
                " VALUES (?, ?, ?, ?)",
                (codigo, apartamento, area, data),
            )
            return codigo
    except sqlite3.IntegrityError as erro:
        # Outras violações (chave estrangeira, por exemplo) são defeito nosso.
        if erro.sqlite_errorname != "SQLITE_CONSTRAINT_UNIQUE":
            raise
        return None


def cancelar_reserva(
    apartamento: str, area: str | None, data: str | None, codigo: str | None
) -> dict | None:
    """Cancela uma reserva ativa DO apartamento; None se ele não tem nenhuma.

    A linha fica com ativa = 0, e o código segue em codigos_emitidos.
    """
    with transacao() as conexao:
        linha = conexao.execute(
            "UPDATE reservas SET ativa = 0"
            " WHERE apartamento = :apartamento AND ativa = 1"
            " AND ((:codigo IS NOT NULL) OR (:area IS NOT NULL AND :data IS NOT NULL))"
            " AND (:codigo IS NULL OR codigo = :codigo)"
            " AND (:area IS NULL OR area = :area)"
            " AND (:data IS NULL OR data = :data)"
            " RETURNING codigo, area, data",
            {"apartamento": apartamento, "area": area, "data": data, "codigo": codigo},
        ).fetchall()
    return dict(linha[0]) if linha else None


def autorizar_visitante(apartamento: str, nome: str, data: str) -> bool:
    """Grava a autorização; False se ela já existia."""
    with transacao() as conexao:
        cursor = conexao.execute(
            "INSERT INTO visitantes (apartamento, nome, data) VALUES (?, ?, ?)"
            " ON CONFLICT (apartamento, nome, data) DO NOTHING",
            (apartamento, nome, data),
        )
        return cursor.rowcount == 1
