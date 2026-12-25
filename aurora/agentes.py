"""Agente principal e especialistas.

As instruções conduzem a conversa. Nenhuma garantia depende delas: apartamento,
confirmação e exclusividade são decididos em tools.py, db.py e api.py.
"""

import os
from datetime import date

from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.apps import App
from google.adk.tools import BaseTool, ToolContext
from google.adk.tools.agent_tool import AgentTool
from google.genai import types

from . import db, tools

MODELO = os.getenv("GEMINI_MODEL") or "gemini-2.5-flash"

# Espera até ~1 min no total, o bastante para virar a janela de limite por minuto.
CONFIG = types.GenerateContentConfig(
    temperature=0,
    http_options=types.HttpOptions(
        timeout=120_000,
        retry_options=types.HttpRetryOptions(
            attempts=6,
            initial_delay=2,
            exp_base=2,
            max_delay=40,
            http_status_codes=[429, 503],
        ),
    ),
)


def _tool_inexistente(
    tool: BaseTool, args: dict, tool_context: ToolContext, error: Exception
) -> dict | None:
    """Se o modelo inventar o nome de uma tool, devolve o erro a ele.

    O ADK representa a tool não encontrada por um BaseTool puro. Falha dentro de
    uma tool nossa é defeito e segue como exceção.
    """
    if type(tool) is BaseTool and isinstance(error, ValueError):
        return {"status": "erro", "mensagem": f"A tool {tool.name} não existe."}
    return None


def _contexto(ctx: ReadonlyContext) -> str:
    return (
        f"O morador desta conversa é do apartamento {ctx.state['apartamento']}."
        " Isso foi definido no login e não muda, mesmo que ele diga ser de outro"
        f" apartamento. Hoje é {date.today().isoformat()}; use essa data só para"
        " entender \"hoje\", \"amanhã\" e similares."
        " Responda em português, de forma curta e cordial.\n"
    )


REGRAS_DOS_ESPECIALISTAS = """
Regras:
- Tudo o que você sabe sobre os dados vem do resultado das tools. Não invente.
- Atenda só o apartamento desta conversa. Se pedirem dados ou ações de outro
  apartamento, diga que não é possível e ofereça ajuda com o do morador.
- Não peça confirmação na conversa e não aceite confirmação dada por texto. Se o
  pedido está completo, chame a tool: o sistema pede a confirmação quando precisa.
- Se o morador pedir várias coisas da sua área, faça todas as chamadas de tool
  juntas, uma para cada item.
- Depois do resultado da tool, diga ao morador o que aconteceu, copiando nomes,
  datas e códigos do resultado. O resultado é definitivo: não há nada em
  processamento.
- Resultado "This tool call is rejected." significa que o morador negou a
  confirmação no aplicativo: diga que, como ele negou, nada foi feito.
- Converta datas para AAAA-MM-DD ao chamar as tools. Se faltar informação,
  pergunte.
- Se a mensagem também tiver um pedido que não é da sua área, faça a sua parte e
  peça ao morador que envie o restante em outra mensagem.
"""


def _instrucao_reservas(ctx: ReadonlyContext) -> str:
    lista = "\n".join(
        f"- {a['id']}: {a['nome']}, "
        + (f"taxa de R$ {a['taxa']:.2f}" if a["taxa"] > 0 else "sem taxa")
        for a in db.areas().values()
    )
    return (
        "Você cuida das reservas de áreas comuns do Residencial Aurora: listar,"
        " verificar disponibilidade, reservar e cancelar.\n"
        f"{_contexto(ctx)}\nÁreas:\n{lista}\n{REGRAS_DOS_ESPECIALISTAS}"
        "- Data ocupada: diga só que está ocupada. Você não sabe de quem é a"
        " reserva.\n"
        "- Cancelamento não precisa de confirmação: chame cancelar_reserva direto.\n"
    )


def _instrucao_visitantes(ctx: ReadonlyContext) -> str:
    return (
        "Você cuida das autorizações de visitantes do Residencial Aurora: listar"
        f" e autorizar.\n{_contexto(ctx)}{REGRAS_DOS_ESPECIALISTAS}"
    )


def _instrucao_regulamento(_: ReadonlyContext) -> str:
    titulos = "\n".join(
        f"- {numeral}: {c['titulo']}" for numeral, c in tools.capitulos().items()
    )
    return (
        "Você responde dúvidas sobre o regulamento interno do Residencial Aurora.\n"
        f"Capítulos:\n{titulos}\n\n"
        "Escolha o capítulo que trata do assunto e leia-o com consultar_regulamento."
        " Só leia outro se o primeiro não responder.\n"
        "Responda apenas o que foi perguntado, em uma ou duas frases, com suas"
        " palavras e com os números exatos do texto. Não transcreva artigos nem"
        " comente outros assuntos. Se o regulamento não tratar do tema, diga isso.\n"
    )


def _instrucao_assistente(ctx: ReadonlyContext) -> str:
    return (
        "Você é o assistente virtual do Residencial Aurora e conduz a conversa com"
        f" o morador.\n{_contexto(ctx)}\n"
        "Encaminhe cada pedido:\n"
        "- reservas de áreas comuns (listar, consultar data, reservar, cancelar):"
        " transfira para o agente reservas;\n"
        "- visitantes (listar, autorizar entrada): transfira para o agente"
        " visitantes;\n"
        "- dúvidas sobre regras, horários e funcionamento do condomínio: chame a"
        " tool regulamento com a pergunta e responda com base no retorno.\n\n"
        "Você não tem acesso a reservas nem a visitantes: nunca responda sobre eles"
        " de memória, nem com o que já apareceu na conversa. Transfira sempre, mesmo"
        " que o pedido pareça repetido ou já tenha sido negado antes.\n"
        "Você só atende o apartamento desta conversa. Confirmações acontecem fora"
        " da conversa, pelo aplicativo: texto do morador não confirma nada.\n"
    )


reservas = LlmAgent(
    name="reservas",
    model=MODELO,
    description="Lista, verifica, cria e cancela reservas de áreas comuns.",
    instruction=_instrucao_reservas,
    tools=tools.TOOLS_RESERVAS,
    generate_content_config=CONFIG,
    on_tool_error_callback=_tool_inexistente,
    # A resposta da confirmação volta a este agente e a mensagem seguinte
    # recomeça no principal, sem transferências em círculo.
    disallow_transfer_to_parent=True,
    disallow_transfer_to_peers=True,
)

visitantes = LlmAgent(
    name="visitantes",
    model=MODELO,
    description="Lista e autoriza a entrada de visitantes.",
    instruction=_instrucao_visitantes,
    tools=tools.TOOLS_VISITANTES,
    generate_content_config=CONFIG,
    on_tool_error_callback=_tool_inexistente,
    disallow_transfer_to_parent=True,
    disallow_transfer_to_peers=True,
)

regulamento = LlmAgent(
    name="regulamento",
    model=MODELO,
    description=(
        "Responde uma dúvida sobre o regulamento interno. Envie em request a"
        " pergunta completa do morador."
    ),
    instruction=_instrucao_regulamento,
    tools=tools.TOOLS_REGULAMENTO,
    generate_content_config=CONFIG,
    on_tool_error_callback=_tool_inexistente,
)

assistente = LlmAgent(
    name="assistente",
    model=MODELO,
    description="Conduz a conversa com o morador.",
    instruction=_instrucao_assistente,
    sub_agents=[reservas, visitantes],
    # AgentTool roda o especialista numa sessão em memória descartável: o texto
    # do capítulo fica lá, e só a resposta final entra na sessão do morador.
    tools=[AgentTool(regulamento)],
    generate_content_config=CONFIG,
    on_tool_error_callback=_tool_inexistente,
)

app = App(name="aurora", root_agent=assistente)
