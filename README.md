# Assistente do Residencial Aurora

Assistente de chat para os moradores, construído com Google ADK e exposto por uma API FastAPI. O modelo decide o caminho da conversa; o código decide o que é permitido.

## Arquitetura

```mermaid
flowchart TD
    M[Morador] -->|HTTP| API[API FastAPI<br/>aurora/api.py]
    API -->|Runner| A[assistente<br/>agente principal]
    A -->|transferência| R[reservas]
    A -->|transferência| V[visitantes]
    A -->|AgentTool| G[regulamento<br/>sessão em memória]
    R -->|tools| DB[(var/aurora.db)]
    V -->|tools| DB
    G -->|um capítulo por vez| MD[dados/regulamento.md]
    API -->|eventos e state| S[(var/sessoes.db)]
    API -->|rotas de verificação| DB
```

| Agente | Responsabilidade | Como é acionado |
|---|---|---|
| `assistente` | Conduz a conversa e encaminha cada pedido. Não tem tools de dados nem o regulamento nas instruções. | Agente principal: recebe toda mensagem nova do morador. |
| `reservas` | Lista, verifica disponibilidade, reserva e cancela áreas comuns. | Transferência a partir do `assistente` (`sub_agents`). |
| `visitantes` | Lista e autoriza visitantes. | Transferência a partir do `assistente` (`sub_agents`). |
| `regulamento` | Lê o capítulo que trata da dúvida e responde só o que foi perguntado. | `AgentTool` chamado pelo `assistente`. |

Todos usam `gemini-2.5-flash` por padrão. Os agentes estão em `aurora/agentes.py`, e as tools, em `aurora/tools.py`.

### Por que transferência em reservas e visitantes

Esses especialistas pedem confirmação ao morador, e a resposta só retoma a ação se chegar ao agente que fez o pedido. Com a transferência, o pedido fica gravado na sessão do morador em nome do especialista, e o Runner devolve a resposta a ele, inclusive depois de reiniciar a API.

Os dois têm `disallow_transfer_to_parent=True` e `disallow_transfer_to_peers=True`. No protótipo feito antes desta implementação, sem esses flags, os agentes ficaram transferindo a conversa entre si 6 vezes depois de uma negação. Com eles, o especialista termina o próprio trabalho e a mensagem seguinte recomeça no `assistente`. O registro está em `notas/adk-confirmacao.md`.

O custo dessa escolha: se uma mensagem mistura reserva e visitante, o especialista faz a parte dele e pede que o morador envie o restante em outra mensagem.

### Por que AgentTool no regulamento

O ADK executa o agente de um `AgentTool` em uma sessão própria, em memória, descartada ao final. O texto do capítulo fica nessa sessão temporária. Na sessão do morador entram apenas a pergunta e a resposta final, então o regulamento não acompanha as mensagens seguintes nem encarece as próximas chamadas.

### Armazenamento

São dois arquivos SQLite em `var/`: `aurora.db`, com os dados do condomínio, e `sessoes.db`, com as conversas, mantido pelo `DatabaseSessionService` do ADK. Não há serviço externo para subir.

## Garantias

### Garantia 1: cobrança ou acesso só com confirmação

Quem decide se uma ação precisa de confirmação é o código, ao registrar as tools. Visitante sempre precisa; reserva precisa quando a área tem taxa e a data está livre.

[`aurora/tools.py:213-223`](aurora/tools.py#L213-L223)

```python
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
```

[`aurora/tools.py:68-78`](aurora/tools.py#L68-L78)

```python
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
```

A confirmação é checada duas vezes. O ADK reavalia a função acima na retomada, e a data pode ter mudado de situação nesse intervalo. Por isso, as próprias tools também só gravam com uma aprovação registrada.

[`aurora/tools.py:21-23`](aurora/tools.py#L21-L23)

```python
def _confirmada(tool_context: ToolContext) -> bool:
    confirmacao = tool_context.tool_confirmation
    return confirmacao is not None and confirmacao.confirmed
```

[`aurora/tools.py:98-106`](aurora/tools.py#L98-L106)

```python
if taxa > 0 and not _confirmada(tool_context):
    if tool_context.tool_confirmation is not None:
        return {"status": "negada", "mensagem": "O morador negou a cobrança."}
    if db.data_ocupada(area, data):
        return {"status": "ocupada", "mensagem": "Data ocupada."}
    return {
        "status": "nao_reservada",
        "mensagem": "A data acabou de ficar livre. Peça a reserva de novo.",
    }
```

[`aurora/tools.py:172-173`](aurora/tools.py#L172-L173)

```python
if not _confirmada(tool_context):
    return {"status": "negada", "mensagem": "Autorização sem confirmação."}
```

A rota de confirmações só aceita um `id` pendente naquela sessão. Qualquer outro, inclusive o de uma confirmação já respondida, recebe `409` antes de o Runner ser chamado. A trava por sessão faz o reenvio ser avaliado só depois do primeiro envio.

[`aurora/api.py:75-80`](aurora/api.py#L75-L80)

```python
respondidos = {r.id for e in eventos for r in e.get_function_responses()}
pendentes = []
for evento in eventos:
    for chamada in evento.get_function_calls():
        if chamada.name != CONFIRMACAO or chamada.id in respondidos:
            continue
```

[`aurora/api.py:155-158`](aurora/api.py#L155-L158)

```python
async with _trava(session_id):
    pendentes = _pendentes((await _sessao(session_id)).events)
    if corpo.id not in {p["id"] for p in pendentes}:
        raise HTTPException(409, "Não há confirmação pendente com esse id.")
```

**Por que não depende do modelo:** a aprovação é um `FunctionResponse` criado pela rota de confirmações. Texto do morador vira mensagem comum e nunca preenche `tool_confirmation`, seja qual for a interpretação do modelo.

### Garantia 2: cada sessão pertence a um apartamento

O apartamento é gravado no state na criação da sessão, único ponto do projeto que escreve essa chave.

[`aurora/api.py:135-139`](aurora/api.py#L135-L139)

```python
sessao = await sessoes.create_session(
    app_name=agentes.app.name,
    user_id=USUARIO,
    state={"apartamento": corpo.apartamento},
)
```

As tools o leem da sessão, e nenhuma tem parâmetro de apartamento.

[`aurora/tools.py:17-18`](aurora/tools.py#L17-L18)

```python
def _apartamento(tool_context: ToolContext) -> str:
    return tool_context.state["apartamento"]
```

O cancelamento filtra pelo apartamento no próprio SQL. Se nada é encontrado, a resposta é a mesma para reserva inexistente e reserva de outro apartamento.

[`aurora/db.py:228-234`](aurora/db.py#L228-L234)

```python
"UPDATE reservas SET ativa = 0"
" WHERE apartamento = :apartamento AND ativa = 1"
" AND ((:codigo IS NOT NULL) OR (:area IS NOT NULL AND :data IS NOT NULL))"
" AND (:codigo IS NULL OR codigo = :codigo)"
" AND (:area IS NULL OR area = :area)"
" AND (:data IS NULL OR data = :data)"
" RETURNING codigo, area, data",
```

[`aurora/tools.py:140-145`](aurora/tools.py#L140-L145)

```python
if cancelada is None:
    # Mesma resposta se a reserva não existe ou se é de outro apartamento.
    return {
        "status": "nao_encontrada",
        "mensagem": "Nenhuma reserva sua com esses dados.",
    }
```

A consulta de agenda devolve só a situação da data.

[`aurora/tools.py:65`](aurora/tools.py#L65)

```python
return {"situacao": "ocupada" if db.data_ocupada(area, data) else "livre"}
```

**Por que não depende do modelo:** o modelo não tem como informar outro apartamento. Um argumento inventado por ele é descartado pelo ADK, porque não existe na assinatura da função. Dados de outro apartamento não chegam ao modelo, então ele não tem o que vazar.

### Garantia 3: nada se perde no reinício

Conversas, eventos, state e confirmações pendentes ficam em SQLite pelo `DatabaseSessionService`, e as reservas e os visitantes, em outro arquivo SQLite.

[`aurora/api.py:28-31`](aurora/api.py#L28-L31)

```python
sessoes = DatabaseSessionService(
    f"sqlite+aiosqlite:///{VAR / 'sessoes.db'}", connect_args={"timeout": 30}
)
runner = Runner(app=agentes.app, session_service=sessoes)
```

[`aurora/db.py:15`](aurora/db.py#L15)

```python
CAMINHO = VAR / "aurora.db"
```

Ao subir, a API cria o que falta no banco e só carrega os dados iniciais se ele for novo.

[`aurora/db.py:109`](aurora/db.py#L109)

```python
novo = not conexao.execute("SELECT 1 FROM apartamentos").fetchone()
```

[`aurora/db.py:118-119`](aurora/db.py#L118-L119)

```python
if novo:
    _carregar_iniciais(conexao)
```

**Por que não depende do modelo:** a persistência é feita pelo Runner e pelas transações das tools. As pendências são recalculadas a partir dos eventos gravados, e não de uma lista em memória.

### Garantia 4: o regulamento é consultado, não carregado

O `assistente` recebe o especialista como `AgentTool`, com o isolamento descrito em Arquitetura.

[`aurora/agentes.py:183-185`](aurora/agentes.py#L183-L185)

```python
# AgentTool roda o especialista numa sessão em memória descartável: o texto
# do capítulo fica lá, e só a resposta final entra na sessão do morador.
tools=[AgentTool(regulamento)],
```

A tool devolve um único capítulo por chamada. Não existe opção de ler o documento inteiro.

[`aurora/tools.py:204-210`](aurora/tools.py#L204-L210)

```python
encontrado = capitulos().get(numeral)
if encontrado is None:
    return {
        "status": "erro",
        "mensagem": f"Capítulo inexistente. Use um destes: {', '.join(capitulos())}.",
    }
return {"capitulo": numeral, **encontrado}
```

**Por que não depende do modelo:** o texto lido fica na sessão temporária do `AgentTool`, seja qual for o capítulo escolhido. A instrução do `assistente` não contém o regulamento. O que chega à sessão do morador é a resposta redigida pelo especialista: sua concisão é pedida na instrução, e o código limita cada leitura a um capítulo.

### Garantia 5: dois moradores, uma reserva

Um índice único parcial impede duas reservas ativas para a mesma área e data. Reservas canceladas ficam fora do índice, então a data volta a ficar disponível.

[`aurora/db.py:40-41`](aurora/db.py#L40-L41)

```sql
CREATE UNIQUE INDEX IF NOT EXISTS uma_reserva_ativa_por_area_e_data
    ON reservas(area, data) WHERE ativa = 1;
```

A gravação tenta o `INSERT` sem confiar em consulta anterior. Se o índice recusar, a tool responde "Data ocupada", sem erro de servidor.

[`aurora/db.py:205-216`](aurora/db.py#L205-L216)

```python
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
```

A transação usa `BEGIN IMMEDIATE`, que obtém a trava de escrita antes de ler. Assim, o sorteio do código e o `INSERT` acontecem sem outra gravação no meio.

[`aurora/db.py:68-74`](aurora/db.py#L68-L74)

```python
conexao.execute("BEGIN IMMEDIATE")
try:
    yield conexao
except BaseException:
    conexao.execute("ROLLBACK")
    raise
conexao.execute("COMMIT")
```

O código novo é sorteado contra `codigos_emitidos`, que guarda todo código que já existiu e que a restauração não apaga.

[`aurora/db.py:183-194`](aurora/db.py#L183-L194)

```python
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
```

**Por que não depende do modelo:** quem recusa a segunda reserva é o SQLite, no instante da gravação. Vale até para processos diferentes gravando ao mesmo tempo.

## Como rodar

### Pré-requisitos

- Python 3.12 ou superior
- [uv](https://docs.astral.sh/uv/)
- Chave de API do [Google AI Studio](https://aistudio.google.com/apikey)

### Variáveis do `.env`

```bash
cp .env.example .env
```

| Variável | Valor |
|---|---|
| `GOOGLE_API_KEY` | Sua chave do Google AI Studio. Obrigatória. |
| `GOOGLE_GENAI_USE_VERTEXAI` | `FALSE`, já preenchido. |
| `GEMINI_MODEL` | Opcional. Modelo de todos os agentes; o padrão é `gemini-2.5-flash`. |

### Instalar, restaurar os dados e subir

```bash
uv sync
uv run python -m aurora.restaurar
uv run uvicorn aurora.api:app --port 8000
```

A API responde em `http://localhost:8000`. Para parar, use Ctrl+C.

### Dados e sessões

- Tudo o que muda fica em `var/`, fora do Git. Os arquivos de `dados/` são apenas lidos.
- O comando de restauração volta reservas e visitantes ao estado de `dados/`. Ele **mantém** as sessões e o registro de códigos já emitidos.
- Para zerar as conversas, pare a API e rode `rm -f var/sessoes.db*`.

### Limites do Gemini

Respostas `429` e `503` são repetidas automaticamente, com até 6 tentativas e espera crescente, o que pode levar cerca de um minuto. Se todas falharem, a API responde `200` com uma mensagem explicando que o assistente está indisponível.

### Exemplos de cada rota

```bash
# Criar sessão (201) e guardar o id
S=$(curl -s -X POST localhost:8000/sessoes \
  -H 'Content-Type: application/json' \
  -d '{"apartamento": "101"}' | sed -E 's/.*"session_id":"([^"]+)".*/\1/')

# Enviar mensagem
curl -s -X POST localhost:8000/sessoes/$S/mensagens \
  -H 'Content-Type: application/json' \
  -d '{"texto": "Reserve o salão de festas para 2030-04-20."}'

# Responder a confirmação: use o id que veio em confirmacoes_pendentes
ID="adk-..."
curl -s -X POST localhost:8000/sessoes/$S/confirmacoes \
  -H 'Content-Type: application/json' \
  -d "{\"id\": \"$ID\", \"confirmado\": true}"

# Ver os eventos da sessão
curl -s localhost:8000/sessoes/$S/eventos

# Rotas de verificação
curl -s localhost:8000/apartamentos/101/reservas
curl -s localhost:8000/apartamentos/302/visitantes
```

| Situação | Status |
|---|---|
| Sessão inexistente | `404` |
| Confirmação que não está pendente na sessão | `409` |
| Apartamento não cadastrado ao criar a sessão | `422` |
| Apartamento não cadastrado nas rotas de verificação | `404` |
