"""Assistente virtual do Residencial Aurora."""

from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent
DADOS = RAIZ / "dados"
VAR = RAIZ / "var"

load_dotenv(RAIZ / ".env")
