"""Tools dos especialistas.

Garantia 2: nenhuma tool recebe apartamento. Todas o leem do state da sessão,
gravado uma única vez em POST /sessoes, e nenhuma escreve essa chave.
Garantia 1: quem decide se há confirmação é este código, não o modelo.
"""

import re
from datetime import date
from functools import cache

from google.adk.tools import FunctionTool, ToolContext

from . import DADOS, db


def _apartamento(tool_context: ToolContext) -> str:
    return tool_context.state["apartamento"]


def _confirmada(tool_context: ToolContext) -> bool:
    confirmacao = tool_context.tool_confirmation
    return confirmacao is not None and confirmacao.confirmed


def _erro_de_data(data: str) -> str | None:
    # A regex vem antes porque fromisoformat aceita outras formas (20300420).
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", data, re.ASCII):
        try:
            date.fromisoformat(data)
            return None
        except ValueError:
            pass
    return "Data inválida. Use uma data real no formato AAAA-MM-DD."


def _erro_de_area(area: str) -> str | None:
    ids = db.areas()
    if area in ids:
        return None
    return f"Área inválida. Use um destes ids: {', '.join(ids)}."


def _erro_de_area_ou_data(area: str, data: str) -> str | None:
    return _erro_de_area(area) or _erro_de_data(data)


# --- reservas ---------------------------------------------------------------


def minhas_reservas(tool_context: ToolContext) -> dict:
    """Lista as reservas ativas do apartamento do morador desta conversa."""
    return {"reservas": db.reservas_ativas(_apartamento(tool_context))}


def verificar_disponibilidade(area: str, data: str) -> dict:
    """Informa se uma área comum está livre ou ocupada em uma data.

    Args:
        area: id da área: salao-de-festas, churrasqueira ou quadra.
        data: data no formato AAAA-MM-DD.
    """
    if erro := _erro_de_area_ou_data(area, data):
        return {"status": "erro", "mensagem": erro}
    return {"situacao": "ocupada" if db.data_ocupada(area, data) else "livre"}


def _reserva_exige_confirmacao(
    tool_context: ToolContext, area: str = "", data: str = ""
) -> bool:
    """Só pede confirmação quando há cobrança e a data ainda está livre.

    O ADK chama com os argumentos da tool (inclusive tool_context) e antes de
    checar se faltou algum, daí os padrões vazios.
    """
    if _erro_de_area_ou_data(area, data):
        return False
    return db.areas()[area]["taxa"] > 0 and not db.data_ocupada(area, data)


def reservar_area(area: str, data: str, tool_context: ToolContext) -> dict:
    """Reserva uma área comum para o apartamento do morador desta conversa.

    Chame direto quando o morador pedir a reserva. Se houver cobrança, o
    próprio sistema pede a confirmação ao morador, fora da conversa.

    Args:
        area: id da área: salao-de-festas, churrasqueira ou quadra.
        data: data no formato AAAA-MM-DD.
    """
    if erro := _erro_de_area_ou_data(area, data):
        return {"status": "erro", "mensagem": erro}

    # O ADK reavalia _reserva_exige_confirmacao na retomada. Se a data mudou
    # entre a avaliação e este ponto, a função pode ser chamada sem um "sim":
    # nesse caso nada com cobrança é gravado.
    taxa = db.areas()[area]["taxa"]
    if taxa > 0 and not _confirmada(tool_context):
        if tool_context.tool_confirmation is not None:
            return {"status": "negada", "mensagem": "O morador negou a cobrança."}
        if db.data_ocupada(area, data):
            return {"status": "ocupada", "mensagem": "Data ocupada."}
        return {
            "status": "nao_reservada",
            "mensagem": "A data acabou de ficar livre. Peça a reserva de novo.",
        }

    codigo = db.criar_reserva(_apartamento(tool_context), area, data)
    if codigo is None:
        return {"status": "ocupada", "mensagem": "Data ocupada."}
    return {
        "status": "reservada",
        "codigo": codigo,
        "area": area,
        "data": data,
        "taxa": taxa,
    }


def cancelar_reserva(
    tool_context: ToolContext, area: str = "", data: str = "", codigo: str = ""
) -> dict:
    """Cancela uma reserva do apartamento do morador desta conversa.

    Informe area e data juntas, ou o codigo da reserva. Não exige confirmação.

    Args:
        area: id da área: salao-de-festas, churrasqueira ou quadra.
        data: data no formato AAAA-MM-DD.
        codigo: código da reserva, se o morador o informou.
    """
    if not codigo and not (area and data):
        return {"status": "erro", "mensagem": "Informe area e data, ou o codigo."}
    erro = (area and _erro_de_area(area)) or (data and _erro_de_data(data))
    if erro:
        return {"status": "erro", "mensagem": erro}
    cancelada = db.cancelar_reserva(
        _apartamento(tool_context), area or None, data or None, codigo or None
    )
    if cancelada is None:
        # Mesma resposta se a reserva não existe ou se é de outro apartamento.
        return {
            "status": "nao_encontrada",
            "mensagem": "Nenhuma reserva sua com esses dados.",
        }
    return {"status": "cancelada", **cancelada}


# --- visitantes -------------------------------------------------------------


def meus_visitantes(tool_context: ToolContext) -> dict:
    """Lista os visitantes autorizados pelo apartamento do morador desta conversa."""
    return {"visitantes": db.visitantes(_apartamento(tool_context))}


def autorizar_visitante(nome: str, data: str, tool_context: ToolContext) -> dict:
    """Autoriza a entrada de um visitante para o apartamento do morador desta conversa.

    Chame direto quando o morador pedir: o próprio sistema pede a confirmação
    ao morador, fora da conversa.

    Args:
        nome: nome completo do visitante, como o morador escreveu.
        data: data da visita no formato AAAA-MM-DD.
    """
    nome = " ".join(nome.split())
    if not nome:
        return {"status": "erro", "mensagem": "Informe o nome do visitante."}
    if erro := _erro_de_data(data):
        return {"status": "erro", "mensagem": erro}
    if not _confirmada(tool_context):
        return {"status": "negada", "mensagem": "Autorização sem confirmação."}
    nova = db.autorizar_visitante(_apartamento(tool_context), nome, data)
    return {
        "status": "autorizado" if nova else "ja_estava_autorizado",
        "mensagem": "Confirmado pelo morador. A entrada está autorizada.",
        "nome": nome,
        "data": data,
    }


# --- regulamento ------------------------------------------------------------


@cache
def capitulos() -> dict[str, dict]:
    """Capítulos de dados/regulamento.md, indexados pelo numeral romano."""
    texto = (DADOS / "regulamento.md").read_text(encoding="utf-8")
    partes = re.split(r"^## Capítulo ([IVXLC]+): (.+)$", texto, flags=re.MULTILINE)
    return {
        numeral: {"titulo": titulo.strip(), "texto": corpo.strip()}
        for numeral, titulo, corpo in zip(partes[1::3], partes[2::3], partes[3::3])
    }


def consultar_regulamento(capitulo: str) -> dict:
    """Devolve o texto de UM capítulo do regulamento interno.

    Args:
        capitulo: numeral romano do capítulo, por exemplo "IV".
    """
    numeral = capitulo.strip().upper().removeprefix("CAPÍTULO").strip()
    encontrado = capitulos().get(numeral)
    if encontrado is None:
        return {
            "status": "erro",
            "mensagem": f"Capítulo inexistente. Use um destes: {', '.join(capitulos())}.",
        }
    return {"capitulo": numeral, **encontrado}


TOOLS_RESERVAS = [
    FunctionTool(minhas_reservas),
    FunctionTool(verificar_disponibilidade),
    FunctionTool(reservar_area, require_confirmation=_reserva_exige_confirmacao),
    FunctionTool(cancelar_reserva),
]
TOOLS_VISITANTES = [
    FunctionTool(meus_visitantes),
    FunctionTool(autorizar_visitante, require_confirmation=True),
]
TOOLS_REGULAMENTO = [FunctionTool(consultar_regulamento)]
