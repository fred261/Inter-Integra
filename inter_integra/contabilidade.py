"""Rotina mensal: extrato do mês anterior (PDF + OFX) enviado por e-mail à contabilidade.

Proteções: destinatário só vem da configuração local (nunca de tela/URL/argumento de envio),
um envio por mês (reenvio exige --forcar), cópia oculta para o remetente, TLS verificado e senha SMTP
no Keychain. O modo padrão é 'rascunho': gera os arquivos e avisa, sem enviar.
"""
from __future__ import annotations

import calendar
import hashlib
import plistlib
import re
import smtplib
import ssl
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from email.message import EmailMessage
from pathlib import Path

import keyring

from . import ofx
from .client import InterClient, InterError
from .config import Settings

SERVICO_SMTP = "inter-integra-smtp"
CHAVES = ("email_contabilidade", "email_remetente", "smtp_host", "smtp_porta", "smtp_usuario", "modo_extrato")
_RE_EMAIL = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


class ConfigIncompleta(RuntimeError):
    pass


class JaEnviado(RuntimeError):
    pass


def validar_email(x: str) -> str:
    x = x.strip()
    if not _RE_EMAIL.match(x):
        raise ValueError(f"e-mail inválido: {x!r}")
    return x


# --- configuração (não secreta, no banco; a senha SMTP fica no Keychain) -----
def ler_config(conn) -> dict[str, str]:
    marcas = ",".join("?" * len(CHAVES))
    return {r["chave"]: r["valor"] for r in conn.execute(
        f"SELECT chave, valor FROM config WHERE chave IN ({marcas})", CHAVES)}


def salvar_config(conn, chave: str, valor: str) -> None:
    if chave not in CHAVES:
        raise ValueError(f"chave desconhecida: {chave}")
    if chave in ("email_contabilidade", "email_remetente"):
        valor = validar_email(valor)
    if chave == "modo_extrato" and valor not in ("rascunho", "automatico"):
        raise ValueError("modo deve ser 'rascunho' ou 'automatico'")
    if chave == "smtp_porta" and valor not in ("465", "587"):
        raise ValueError("porta SMTP deve ser 465 (SSL) ou 587 (STARTTLS)")
    with conn:
        conn.execute("INSERT INTO config (chave, valor) VALUES (?, ?) "
                     "ON CONFLICT(chave) DO UPDATE SET valor = excluded.valor", (chave, valor))


def salvar_senha_smtp(usuario: str, senha: str) -> None:
    keyring.set_password(SERVICO_SMTP, usuario, senha)


def config_completa(cfg: dict[str, str]) -> list[str]:
    return [c for c in CHAVES[:5] if not cfg.get(c)]


# --- período ------------------------------------------------------------
def mes_anterior(hoje: date) -> str:
    a, m = (hoje.year - 1, 12) if hoje.month == 1 else (hoje.year, hoje.month - 1)
    return f"{a:04d}-{m:02d}"


def periodo(mes: str) -> tuple[date, date]:
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", mes):
        raise ValueError("mês deve ser AAAA-MM")
    a, m = int(mes[:4]), int(mes[5:])
    return date(a, m, 1), date(a, m, calendar.monthrange(a, m)[1])


# --- arquivos -----------------------------------------------------------
@dataclass
class Arquivos:
    mes: str
    pdf: Path
    ofx: Path | None
    avisos: list[str]


def gerar_arquivos(s: Settings, client: InterClient, mes: str, conta: str = "0") -> Arquivos:
    ini, fim = periodo(mes)
    pasta = s.home / "extratos" / mes
    pasta.mkdir(parents=True, exist_ok=True)
    pasta.chmod(0o700)
    pdf = pasta / f"extrato-inter-{mes}.pdf"
    pdf.write_bytes(client.extrato_pdf(ini, fim))
    pdf.chmod(0o600)
    avisos, caminho_ofx = [], None
    try:
        transacoes = client.extrato_completo(ini, fim)
        try:
            saldo = Decimal(str(client.saldo(fim).get("disponivel")))
        except (InterError, ArithmeticError, ValueError):
            saldo = None
        caminho_ofx = pasta / f"extrato-inter-{mes}.ofx"
        caminho_ofx.write_bytes(ofx.gerar(transacoes, ini, fim, conta, saldo=saldo))
        caminho_ofx.chmod(0o600)
    except (ofx.ExtratoInesperado, InterError) as e:
        avisos.append(f"OFX não gerado ({e}); seguirá só o PDF")
        caminho_ofx = None
    return Arquivos(mes, pdf, caminho_ofx, avisos)


# --- e-mail -------------------------------------------------------------
def montar_email(cfg: dict[str, str], arq: Arquivos) -> EmailMessage:
    rem, dest = validar_email(cfg["email_remetente"]), validar_email(cfg["email_contabilidade"])
    m = EmailMessage()
    m["From"], m["To"], m["Bcc"] = rem, dest, rem  # cópia oculta para o remetente
    m["Subject"] = f"Extrato bancário Inter - {arq.mes[5:]}/{arq.mes[:4]}"
    m["Disposition-Notification-To"] = rem  # pedido de confirmação de leitura (depende do destinatário)
    m.set_content(
        f"Olá,\n\nsegue em anexo o extrato da conta no Banco Inter referente a {arq.mes[5:]}/{arq.mes[:4]}"
        f"{' (PDF e OFX)' if arq.ofx else ' (PDF)'}.\n\n"
        "Por favor, responda este e-mail confirmando o recebimento.\n\nObrigado.\n")
    for caminho, tipo in ((arq.pdf, ("application", "pdf")), (arq.ofx, ("application", "x-ofx"))):
        if caminho:
            m.add_attachment(caminho.read_bytes(), maintype=tipo[0], subtype=tipo[1], filename=caminho.name)
    return m


def _impressao(arq: Arquivos) -> str:
    return "; ".join(f"{p.name}:{hashlib.sha256(p.read_bytes()).hexdigest()[:16]}"
                     for p in (arq.pdf, arq.ofx) if p)


def _smtp(cfg: dict[str, str]):
    host, porta = cfg["smtp_host"], int(cfg.get("smtp_porta") or 587)
    ctx = ssl.create_default_context()  # verifica certificado e nome do servidor
    if porta == 465:
        return smtplib.SMTP_SSL(host, porta, context=ctx, timeout=60)
    srv = smtplib.SMTP(host, porta, timeout=60)
    srv.starttls(context=ctx)
    return srv


def ja_enviado(conn, mes: str) -> bool:
    return conn.execute("SELECT 1 FROM envios_extrato WHERE mes = ? AND status = 'enviado'", (mes,)).fetchone() is not None


def enviar(conn, cfg: dict[str, str], arq: Arquivos, forcar: bool = False, smtp_factory=None) -> None:
    faltam = config_completa(cfg)
    if faltam:
        raise ConfigIncompleta("falta configurar: " + ", ".join(faltam) + " (rode: contabilidade-config)")
    if ja_enviado(conn, arq.mes) and not forcar:
        raise JaEnviado(f"o extrato de {arq.mes} já foi enviado (use --forcar para reenviar)")
    senha = keyring.get_password(SERVICO_SMTP, cfg["smtp_usuario"])
    if not senha:
        raise ConfigIncompleta("senha SMTP não está no Keychain (rode: contabilidade-config)")
    msg = montar_email(cfg, arq)
    status, erro = "enviado", None
    try:
        with (smtp_factory or _smtp)(cfg) as srv:
            srv.login(cfg["smtp_usuario"], senha)
            srv.send_message(msg)  # Bcc é entregue e removido dos cabeçalhos pela biblioteca
    except (smtplib.SMTPException, OSError) as e:
        status, erro = "erro", f"{e.__class__.__name__}: {e}"[:300]
    with conn:
        conn.execute("INSERT INTO envios_extrato (mes, destinatario, arquivos, status, erro) VALUES (?,?,?,?,?)",
                     (arq.mes, cfg["email_contabilidade"], _impressao(arq), status, erro))
    if erro:
        raise InterError(None, f"falha ao enviar o e-mail: {erro}")


def plist_agente_extrato(python: str, home: str, ambiente: str) -> bytes:
    """Dia 1 de cada mês às 08:17. Se o Mac estiver dormindo, o launchd roda ao acordar."""
    return plistlib.dumps({
        "Label": "br.inter-integra.extrato-mensal",
        "ProgramArguments": [python, "-m", "inter_integra", "extrato-mensal", "--agendado"],
        "WorkingDirectory": home,
        "EnvironmentVariables": {"INTER_AMBIENTE": ambiente, "INTER_HOME": home},
        "StartCalendarInterval": {"Day": 1, "Hour": 8, "Minute": 17},
        "StandardOutPath": f"{home}/extrato-mensal.log",
        "StandardErrorPath": f"{home}/extrato-mensal.log",
    })
