"""Gera OFX 1.0.2 (SGML) a partir das transações do extrato do Inter.

ATENÇÃO: os nomes dos campos de cada transação não aparecem na documentação pública do Inter;
o mapeamento abaixo é defensivo (aceita variações) e precisa ser validado com uma resposta real
e com o sistema da contabilidade. `estrutura()` mostra os campos reais sem expor valores.
"""
from __future__ import annotations

import hashlib
from datetime import date
from decimal import Decimal, InvalidOperation

BANCO_INTER = "077"
CAMPOS_DATA = ("dataEntrada", "dataTransacao", "dataInclusao", "data")
CAMPOS_ID = ("idTransacao", "codigoTransacao", "id")


class ExtratoInesperado(ValueError):
    pass


def _data(t: dict) -> date:
    for c in CAMPOS_DATA:
        if t.get(c):
            try:
                return date.fromisoformat(str(t[c])[:10])
            except ValueError:
                continue
    raise ExtratoInesperado("transação sem data reconhecível")


def _valor(t: dict) -> Decimal:
    try:
        v = Decimal(str(t["valor"]).replace(",", "."))
    except (KeyError, InvalidOperation):
        raise ExtratoInesperado("transação sem valor reconhecível") from None
    op = str(t.get("tipoOperacao", "")).upper()
    if op == "D":
        return -abs(v)
    if op == "C":
        return abs(v)
    if v == 0:
        raise ExtratoInesperado("transação sem tipo de operação (D/C)")
    return v  # sem D/C: confia no sinal


def _memo(t: dict) -> str:
    partes = [str(t[c]).strip() for c in ("titulo", "descricao") if t.get(c)]
    txt = " - ".join(dict.fromkeys(partes)) or str(t.get("tipoTransacao", "")) or "Movimentação"
    return " ".join(txt.replace("&", "e").replace("<", " ").replace(">", " ").split())[:120]


def estrutura(transacoes: list[dict]) -> str:
    """Nomes dos campos e tipos, sem valores (seguro para colar numa conversa)."""
    campos: dict[str, str] = {}
    for t in transacoes:
        for k, v in t.items():
            campos.setdefault(k, type(v).__name__ + (f"({', '.join(sorted(v))})" if isinstance(v, dict) else ""))
    return "\n".join(f"{k}: {v}" for k, v in sorted(campos.items())) or "(nenhuma transação)"


def gerar(transacoes: list[dict], inicio: date, fim: date, conta: str = "0", hoje: date | None = None,
          saldo: Decimal | None = None) -> bytes:
    hoje = hoje or date.today()
    linhas, vistos = [], {}
    for t in transacoes:
        d, v, memo = _data(t), _valor(t), _memo(t)
        base = next((str(t[c]) for c in CAMPOS_ID if t.get(c)), f"{d}|{v}|{memo}")
        fitid = hashlib.sha1(base.encode()).hexdigest()[:20]
        vistos[fitid] = n = vistos.get(fitid, 0) + 1
        if n > 1:  # movimentações idênticas no mesmo dia continuam com FITID único e estável
            fitid = f"{fitid}{n}"
        linhas.append((d, v, memo, fitid))
    linhas.sort(key=lambda x: x[0])
    tr = "".join(
        f"<STMTTRN><TRNTYPE>{'CREDIT' if v > 0 else 'DEBIT'}<DTPOSTED>{d:%Y%m%d}120000"
        f"<TRNAMT>{v:.2f}<FITID>{f}<MEMO>{m}</STMTTRN>\n" for d, v, m, f in linhas)
    bal = (f"<LEDGERBAL><BALAMT>{saldo:.2f}<DTASOF>{fim:%Y%m%d}120000</LEDGERBAL>\n" if saldo is not None else "")
    corpo = (
        "OFXHEADER:100\nDATA:OFXSGML\nVERSION:102\nSECURITY:NONE\nENCODING:USASCII\nCHARSET:1252\n"
        "COMPRESSION:NONE\nOLDFILEUID:NONE\nNEWFILEUID:NONE\n\n<OFX>\n"
        f"<SIGNONMSGSRSV1><SONRS><STATUS><CODE>0<SEVERITY>INFO</STATUS><DTSERVER>{hoje:%Y%m%d}120000"
        "<LANGUAGE>POR</SONRS></SIGNONMSGSRSV1>\n"
        "<BANKMSGSRSV1><STMTTRNRS><TRNUID>1<STATUS><CODE>0<SEVERITY>INFO</STATUS>\n"
        f"<STMTRS><CURDEF>BRL<BANKACCTFROM><BANKID>{BANCO_INTER}<ACCTID>{conta}<ACCTTYPE>CHECKING</BANKACCTFROM>\n"
        f"<BANKTRANLIST><DTSTART>{inicio:%Y%m%d}120000<DTEND>{fim:%Y%m%d}120000\n{tr}</BANKTRANLIST>\n"
        f"{bal}</STMTRS></STMTTRNRS></BANKMSGSRSV1>\n</OFX>\n")
    return corpo.encode("cp1252", errors="replace")
