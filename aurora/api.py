"""API do assistente. Uso: uv run uvicorn aurora.api:app --port 8000"""

import asyncio
import logging
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary

import httpx
from fastapi import FastAPI, HTTPException
from google.adk.agents.invocation_context import LlmCallsLimitExceededError
from google.adk.agents.run_config import RunConfig
from google.adk.events import Event
from google.adk.runners import Runner
from google.adk.sessions import DatabaseSessionService, Session
from google.genai import errors, types
from pydantic import BaseModel, StrictBool

from . import VAR, agentes, db

log = logging.getLogger("aurora")

# O contrato identifica a conversa só pelo session_id, então o user_id do ADK é
# fixo. Quem é o morador está em state["apartamento"].
USUARIO = "morador"
CONFIRMACAO = "adk_request_confirmation"

db.inicializar()
sessoes = DatabaseSessionService(
    f"sqlite+aiosqlite:///{VAR / 'sessoes.db'}", connect_args={"timeout": 30}
)
runner = Runner(app=agentes.app, session_service=sessoes)

# Uma execução por vez em cada sessão: o segundo envio da mesma confirmação só é
# avaliado depois do primeiro, e então já não a encontra pendente.
_travas: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


@asynccontextmanager
async def _ciclo_de_vida(_: FastAPI):
    yield
    await runner.close()


app = FastAPI(title="Residencial Aurora", lifespan=_ciclo_de_vida)


class NovaSessao(BaseModel):
    apartamento: str


class Mensagem(BaseModel):
    texto: str


class RespostaConfirmacao(BaseModel):
    id: str
    confirmado: StrictBool


def _trava(session_id: str) -> asyncio.Lock:
    return _travas.setdefault(session_id, asyncio.Lock())


async def _sessao(session_id: str) -> Session:
    sessao = await sessoes.get_session(
        app_name=agentes.app.name, user_id=USUARIO, session_id=session_id
    )
    if sessao is None:
        raise HTTPException(404, "Sessão não encontrada.")
    return sessao


def _pendentes(eventos: list[Event]) -> list[dict]:
    """Pedidos de confirmação da sessão que o morador ainda não respondeu."""
    respondidos = {r.id for e in eventos for r in e.get_function_responses()}
    pendentes = []
    for evento in eventos:
        for chamada in evento.get_function_calls():
            if chamada.name != CONFIRMACAO or chamada.id in respondidos:
                continue
            original = (chamada.args or {})["originalFunctionCall"]
            pendentes.append(
                {
                    "id": chamada.id,
                    "acao": original["name"],
                    "detalhes": original.get("args") or {},
                }
            )
    return pendentes


def _texto_final(evento: Event) -> str:
    if not evento.is_final_response() or not evento.content:
        return ""
    return "".join(
        p.text for p in evento.content.parts or [] if p.text and not p.thought
    ).strip()


async def _executar(session_id: str, conteudo: types.Content) -> dict:
    textos: list[str] = []
    falhou = False
    try:
        async for evento in runner.run_async(
            user_id=USUARIO,
            session_id=session_id,
            new_message=conteudo,
            run_config=RunConfig(max_llm_calls=20),
        ):
            if texto := _texto_final(evento):
                textos.append(texto)
            if evento.error_code:
                log.warning("Modelo: %s %s", evento.error_code, evento.error_message)
                falhou = True
    except (errors.APIError, httpx.HTTPError, LlmCallsLimitExceededError):
        log.exception("Falha do modelo na sessão %s", session_id)
        falhou = True

    # Relê do banco: vale o que foi gravado, não o que passou por aqui.
    pendentes = _pendentes((await _sessao(session_id)).events)
    if falhou and not textos:
        textos.append(
            "O assistente está indisponível no momento e não consegui concluir a"
            " resposta. Antes de repetir o pedido, consulte suas reservas ou seus"
            " visitantes, porque a ação pode já ter sido registrada."
        )
    return {"resposta": "\n".join(textos), "confirmacoes_pendentes": pendentes}


@app.post("/sessoes", status_code=201)
async def criar_sessao(corpo: NovaSessao) -> dict:
    if not db.apartamento_existe(corpo.apartamento):
        raise HTTPException(422, "Apartamento não cadastrado.")
    # Garantia 2: único lugar do projeto que escreve o apartamento.
    sessao = await sessoes.create_session(
        app_name=agentes.app.name,
        user_id=USUARIO,
        state={"apartamento": corpo.apartamento},
    )
    return {"session_id": sessao.id}


@app.post("/sessoes/{session_id}/mensagens")
async def enviar_mensagem(session_id: str, corpo: Mensagem) -> dict:
    await _sessao(session_id)
    async with _trava(session_id):
        return await _executar(
            session_id, types.Content(role="user", parts=[types.Part(text=corpo.texto)])
        )


@app.post("/sessoes/{session_id}/confirmacoes")
async def responder_confirmacao(session_id: str, corpo: RespostaConfirmacao) -> dict:
    await _sessao(session_id)
    async with _trava(session_id):
        pendentes = _pendentes((await _sessao(session_id)).events)
        if corpo.id not in {p["id"] for p in pendentes}:
            raise HTTPException(409, "Não há confirmação pendente com esse id.")
        resposta = types.FunctionResponse(
            id=corpo.id, name=CONFIRMACAO, response={"confirmed": corpo.confirmado}
        )
        return await _executar(
            session_id,
            types.Content(role="user", parts=[types.Part(function_response=resposta)]),
        )


@app.get("/sessoes/{session_id}/eventos")
async def listar_eventos(session_id: str) -> list[dict]:
    return [e.model_dump(mode="json") for e in (await _sessao(session_id)).events]


def _exigir_apartamento(numero: str) -> None:
    if not db.apartamento_existe(numero):
        raise HTTPException(404, "Apartamento não cadastrado.")


@app.get("/apartamentos/{numero}/reservas")
def listar_reservas(numero: str) -> list[dict]:
    _exigir_apartamento(numero)
    return db.reservas_ativas(numero)


@app.get("/apartamentos/{numero}/visitantes")
def listar_visitantes(numero: str) -> list[dict]:
    _exigir_apartamento(numero)
    return db.visitantes(numero)
