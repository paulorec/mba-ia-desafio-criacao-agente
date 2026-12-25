"""Volta reservas e visitantes ao estado de dados/*.json.

Uso: uv run python -m aurora.restaurar

Os códigos já emitidos também são preservados (tabela codigos_emitidos), para que
uma reserva nova nunca repita um código, nem depois da restauração.

As sessões são preservadas de propósito: conversa não é dado do condomínio, e
as tools consultam o banco a cada pedido, então uma conversa antiga nunca
responde com reserva que já não existe. Para zerar também as conversas, pare a
API e apague var/sessoes.db*.
"""

from . import db

if __name__ == "__main__":
    db.restaurar()
    print("Reservas e visitantes restaurados a partir de dados/. Sessões mantidas.")
