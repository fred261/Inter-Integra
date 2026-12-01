"""Cliente HTTP da API Banking do Inter: mTLS, cache de token, saldo e extrato."""
from __future__ import annotations
import json
import os
import sqlite3
import time
from datetime import date, datetime, timedelta

import httpx

from . import db
from .config import Settings

ESCOPOS_PADRAO = "extrato.read"
ESCOPO_PIX_WRITE = "pagamento-pix.write"
ESCOPO_PIX_READ = "pagamento-pix.read"
ESCOPO_BOLETO_WRITE = "pagamento-boleto.write"
ESCOPO_BOLETO_READ = "pagamento-boleto.read"
MARGEM_TOKEN_S = 120  # renova antes de expirar; o endpoint de token limita a 5/min
MAX_DIAS_EXTRATO = 90


class InterError(RuntimeError):
    def __init__(self, status: int | None, mensagem: str):
        super().__init__(f"HTTP {status}: {mensagem}" if status else mensagem)
        self.status = status


class InterClient:
    def __init__(self, settings: Settings, client_id: str, client_secret: str,
                 http: httpx.Client | None = None, conta_corrente: str | None = None):
        self.s = settings
        self._id, self._secret = client_id, client_secret
        self.conta = conta_corrente or os.environ.get("INTER_CONTA_CORRENTE")
        self.http = http or httpx.Client(
            base_url=settings.base_url,
            cert=(str(settings.cert_path), str(settings.key_path)),
            timeout=30,
        )
        self._cache_path = settings.home / "token_cache.json"

    # --- token -------------------------------------------------------
    def _ler_cache(self, escopos: str) -> str | None:
        try:
            c = json.loads(self._cache_path.read_text())
        except (OSError, ValueError):
            return None
        if (c.get("ambiente") == self.s.ambiente and c.get("escopos") == escopos
                and c.get("expira_em", 0) - MARGEM_TOKEN_S > time.time()):
            return c["access_token"]
        return None

    def _gravar_cache(self, escopos: str, token: str, expires_in: int) -> None:
        dados = {"ambiente": self.s.ambiente, "escopos": escopos, "access_token": token,
                 "expira_em": time.time() + expires_in}
        fd = os.open(self._cache_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(dados, f)

    def token(self, escopos: str = ESCOPOS_PADRAO, forcar: bool = False) -> str:
        if not forcar and (t := self._ler_cache(escopos)):
            return t
        r = self.http.post("/oauth/v2/token", data={
            "client_id": self._id, "client_secret": self._secret,
            "grant_type": "client_credentials", "scope": escopos})
        self._log("/oauth/v2/token", r.status_code, "token")
        if r.status_code != 200:
            raise InterError(r.status_code, _resumo(r))
        j = r.json()
        self._gravar_cache(escopos, j["access_token"], int(j["expires_in"]))
        return j["access_token"]

    # --- requisições -------------------------------------------------
    def _log(self, endpoint: str, status: int | None, resumo: str) -> None:
        """Melhor esforço: falha no log nunca pode derrubar (nem mascarar) uma chamada à API."""
        try:
            if not self.s.db_path.exists():
                return
            conn = db.connect(self.s.db_path, timeout=1.0)
            try:
                with conn:
                    conn.execute("INSERT INTO log (endpoint, status_http, resumo) VALUES (?, ?, ?)",
                                 (endpoint, status, resumo[:200]))
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    def _chamar(self, metodo: str, caminho: str, escopos: str, params: dict | None = None,
                json_body: dict | None = None, headers: dict | None = None, bruto: bool = False):
        for tentativa in (1, 2):
            h = {"Authorization": f"Bearer {self.token(escopos, forcar=tentativa == 2)}"}
            if self.conta:
                h["x-conta-corrente"] = self.conta
            h.update(headers or {})
            r = self.http.request(metodo, caminho, params=params, json=json_body, headers=h)
            self._log(caminho, r.status_code, "" if r.is_success else _resumo(r))
            if r.status_code == 401 and tentativa == 1:
                continue  # token pode ter sido revogado: renova uma vez
            break
        if not r.is_success:
            raise InterError(r.status_code, _resumo(r))
        if bruto:
            return r
        return r.json() if r.content else None  # DELETE devolve 204 sem corpo

    def get(self, caminho: str, params: dict | None = None, escopos: str = ESCOPOS_PADRAO):
        return self._chamar("GET", caminho, escopos, params=params)

    # --- endpoints ---------------------------------------------------
    def saldo(self, data: date | None = None) -> dict:
        return self.get("/banking/v2/saldo", {"dataSaldo": data.isoformat()} if data else None)

    def incluir_pix(self, payload: dict, id_idempotente: str) -> dict:
        """POST /banking/v2/pix. O mesmo id_idempotente nunca duplica o pagamento."""
        return self._chamar("POST", "/banking/v2/pix", ESCOPO_PIX_WRITE, json_body=payload,
                            headers={"x-id-idempotente": id_idempotente})

    def consultar_pix(self, codigo_solicitacao: str) -> dict:
        return self.get(f"/banking/v2/pix/{codigo_solicitacao}", escopos=ESCOPO_PIX_READ)

    def incluir_boleto(self, payload: dict) -> dict:
        """POST /banking/v2/pagamento. ATENÇÃO: a API não tem cabeçalho de idempotência para
        boleto; quem chama deve garantir que não reenvia às cegas (ver boletos.enviar)."""
        return self._chamar("POST", "/banking/v2/pagamento", ESCOPO_BOLETO_WRITE, json_body=payload)

    def buscar_boletos(self, **filtros) -> list[dict]:
        return self.get("/banking/v2/pagamento", filtros or None, escopos=ESCOPO_BOLETO_READ)

    def cancelar_boleto(self, codigo_transacao: str) -> None:
        self._chamar("DELETE", f"/banking/v2/pagamento/{codigo_transacao}", ESCOPO_BOLETO_WRITE)

    def extrato_pdf(self, inicio: date, fim: date) -> bytes:
        """GET /banking/v2/extrato/exportar. A documentação mostra {"pdf": "<texto>"} (base64);
        aceita também o PDF direto, por segurança."""
        _validar_periodo(inicio, fim)
        r = self._chamar("GET", "/banking/v2/extrato/exportar", ESCOPOS_PADRAO, bruto=True,
                         params={"dataInicio": inicio.isoformat(), "dataFim": fim.isoformat()})
        if r.content.startswith(b"%PDF"):
            return r.content
        import base64
        try:
            pdf = base64.b64decode(r.json()["pdf"], validate=False)
        except (ValueError, KeyError, TypeError):
            raise InterError(r.status_code, "resposta do extrato em PDF em formato inesperado") from None
        if not pdf.startswith(b"%PDF"):
            raise InterError(r.status_code, "o extrato recebido não é um PDF válido")
        return pdf

    def extrato(self, inicio: date, fim: date) -> dict:
        _validar_periodo(inicio, fim)
        return self.get("/banking/v2/extrato",
                        {"dataInicio": inicio.isoformat(), "dataFim": fim.isoformat()})

    def extrato_completo(self, inicio: date, fim: date, tamanho: int = 50) -> list[dict]:
        """Todas as transações do período, percorrendo a paginação."""
        _validar_periodo(inicio, fim)
        itens, pagina = [], 0
        while True:
            j = self.get("/banking/v2/extrato/completo", {
                "dataInicio": inicio.isoformat(), "dataFim": fim.isoformat(),
                "pagina": pagina, "tamanhoPagina": tamanho})
            itens += j.get("transacoes", [])
            pagina += 1
            if j.get("ultimaPagina", True) or pagina >= j.get("totalPaginas", 1):
                return itens


def _validar_periodo(inicio: date, fim: date) -> None:
    if fim < inicio:
        raise ValueError("dataFim anterior a dataInicio")
    if (fim - inicio) > timedelta(days=MAX_DIAS_EXTRATO):
        raise ValueError(f"período máximo de {MAX_DIAS_EXTRATO} dias")


def _resumo(r: httpx.Response) -> str:
    return r.text[:200].replace("\n", " ")


def parse_data(txt: str) -> date:
    return datetime.strptime(txt, "%Y-%m-%d").date()
