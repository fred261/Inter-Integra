import base64
import email
import stat
from datetime import date
from email import policy

import httpx
import keyring
import keyring.backend
import pytest

from inter_integra import __main__ as cli, contabilidade as ct, db, entrada, ofx
from inter_integra.client import InterClient, InterError
from inter_integra.config import Settings, ensure_home

PDF = b"%PDF-1.4\n% extrato de teste\n"
TRANSACOES = [
    {"dataEntrada": "2026-11-03", "tipoOperacao": "D", "valor": "100.00", "titulo": "Pix enviado", "descricao": "ANA & CIA"},
    {"dataEntrada": "2026-11-05", "tipoOperacao": "C", "valor": "2500.50", "titulo": "Pix recebido", "idTransacao": "abc-1"},
]


class MemoryKeyring(keyring.backend.KeyringBackend):
    priority = 1

    def __init__(self):
        self.d = {}

    def set_password(self, s, u, p):
        self.d[(s, u)] = p

    def get_password(self, s, u):
        return self.d.get((s, u))

    def delete_password(self, s, u):
        self.d.pop((s, u), None)


@pytest.fixture(autouse=True)
def kr():
    keyring.set_keyring(MemoryKeyring())


@pytest.fixture
def env(tmp_path):
    s = Settings(home=tmp_path / "p")
    ensure_home(s)
    conn = db.init_db(s.db_path)
    for k, v in {"email_contabilidade": "contador@exemplo.com.br", "email_remetente": "dono@exemplo.com",
                 "smtp_host": "smtp.exemplo.com", "smtp_porta": "587", "smtp_usuario": "dono@exemplo.com",
                 "modo_extrato": "rascunho"}.items():
        ct.salvar_config(conn, k, v)
    ct.salvar_senha_smtp("dono@exemplo.com", "senha-de-app")
    return s, conn


def inter(s, pdf_resp=None, transacoes=TRANSACOES):
    def h(req):
        p = req.url.path
        if p == "/oauth/v2/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if p.endswith("/extrato/exportar"):
            return pdf_resp(req) if pdf_resp else httpx.Response(200, json={"pdf": base64.b64encode(PDF).decode()})
        if p.endswith("/extrato/completo"):
            return httpx.Response(200, json={"transacoes": transacoes, "totalPaginas": 1, "ultimaPagina": True})
        if p.endswith("/saldo"):
            return httpx.Response(200, json={"disponivel": 1234.5})
        return httpx.Response(404)
    return InterClient(s, "i", "s", http=httpx.Client(base_url=s.base_url, transport=httpx.MockTransport(h)))


class FakeSMTP:
    enviados, logins = [], []

    def __init__(self, *a, falhar=False, **k):
        self.falhar = falhar

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, u, p):
        FakeSMTP.logins.append((u, p))

    def send_message(self, m):
        if self.falhar:
            import smtplib
            raise smtplib.SMTPAuthenticationError(535, b"bad")
        FakeSMTP.enviados.append(m)


@pytest.fixture(autouse=True)
def limpa():
    FakeSMTP.enviados, FakeSMTP.logins = [], []


# --- período --------------------------------------------------------------
def test_mes_anterior_e_periodo():
    assert ct.mes_anterior(date(2026, 12, 1)) == "2026-11"
    assert ct.mes_anterior(date(2027, 1, 1)) == "2026-12"
    assert ct.periodo("2028-02") == (date(2028, 2, 1), date(2028, 2, 29))
    for ruim in ("2026-13", "26-11", "2026/11", "x"):
        with pytest.raises(ValueError):
            ct.periodo(ruim)


# --- OFX ------------------------------------------------------------------
def test_ofx_estrutura_e_valores():
    o = ofx.gerar(TRANSACOES, date(2026, 11, 1), date(2026, 11, 30), "123", date(2026, 12, 1), saldo=ofx.Decimal("1234.50")).decode("cp1252")
    assert o.startswith("OFXHEADER:100") and "<BANKID>077<ACCTID>123" in o
    assert "<TRNTYPE>DEBIT<DTPOSTED>20261103120000<TRNAMT>-100.00" in o
    assert "<TRNTYPE>CREDIT<DTPOSTED>20261105120000<TRNAMT>2500.50<FITID>" in o
    assert "ANA e CIA" in o and "&" not in o.split("<OFX>")[1]  # sem '&' cru no SGML
    assert "<LEDGERBAL><BALAMT>1234.50" in o


def test_ofx_fitid_estavel_e_unico_para_movimentos_identicos():
    igual = [{"dataEntrada": "2026-11-03", "tipoOperacao": "D", "valor": "10.00", "titulo": "Tarifa"}] * 2
    a = ofx.gerar(igual, date(2026, 11, 1), date(2026, 11, 30)).decode()
    b = ofx.gerar(igual, date(2026, 11, 1), date(2026, 11, 30)).decode()
    ids = [x.split("<MEMO>")[0] for x in a.split("<FITID>")[1:]]
    assert len(set(ids)) == 2 and a == b


def test_ofx_recusa_formato_inesperado_e_estrutura_nao_vaza_valores():
    with pytest.raises(ofx.ExtratoInesperado):
        ofx.gerar([{"foo": 1}], date(2026, 11, 1), date(2026, 11, 30))
    rel = ofx.estrutura(TRANSACOES)
    assert "valor: str" in rel and "2500" not in rel and "ANA" not in rel


# --- PDF do extrato -----------------------------------------------------
def test_extrato_pdf_aceita_json_base64_e_pdf_direto_e_recusa_lixo(env):
    s, _ = env
    assert inter(s).extrato_pdf(date(2026, 11, 1), date(2026, 11, 30)) == PDF
    assert inter(s, lambda r: httpx.Response(200, content=PDF)).extrato_pdf(date(2026, 11, 1), date(2026, 11, 30)) == PDF
    with pytest.raises(InterError, match="não é um PDF"):
        inter(s, lambda r: httpx.Response(200, json={"pdf": base64.b64encode(b"nada").decode()})).extrato_pdf(date(2026, 11, 1), date(2026, 11, 30))
    with pytest.raises(InterError, match="inesperado"):
        inter(s, lambda r: httpx.Response(200, json={"x": 1})).extrato_pdf(date(2026, 11, 1), date(2026, 11, 30))


def test_gerar_arquivos_permissoes_e_ofx_opcional(env):
    s, _ = env
    arq = ct.gerar_arquivos(s, inter(s), "2026-11", "123")
    assert arq.pdf.read_bytes() == PDF and arq.ofx and not arq.avisos
    assert stat.S_IMODE(arq.pdf.stat().st_mode) == 0o600 and stat.S_IMODE(arq.pdf.parent.stat().st_mode) == 0o700
    ruim = ct.gerar_arquivos(s, inter(s, transacoes=[{"foo": 1}]), "2026-10")
    assert ruim.pdf.exists() and ruim.ofx is None and "OFX não gerado" in ruim.avisos[0]  # PDF segue


# --- e-mail ---------------------------------------------------------------
def test_email_anexos_cabecalhos_e_bcc(env):
    s, conn = env
    arq = ct.gerar_arquivos(s, inter(s), "2026-11")
    m = ct.montar_email(ct.ler_config(conn), arq)
    assert m["To"] == "contador@exemplo.com.br" and m["Bcc"] == "dono@exemplo.com"
    assert m["Disposition-Notification-To"] == "dono@exemplo.com" and "11/2026" in m["Subject"]
    nomes = sorted(p.get_filename() for p in m.iter_attachments())
    assert nomes == ["extrato-inter-2026-11.ofx", "extrato-inter-2026-11.pdf"]
    assert "confirmando o recebimento" in m.get_body().get_content()


def test_envio_uma_vez_por_mes_e_registro(env):
    s, conn = env
    cfg = ct.ler_config(conn)
    arq = ct.gerar_arquivos(s, inter(s), "2026-11")
    ct.enviar(conn, cfg, arq, smtp_factory=lambda c: FakeSMTP())
    assert FakeSMTP.logins == [("dono@exemplo.com", "senha-de-app")] and len(FakeSMTP.enviados) == 1
    with pytest.raises(ct.JaEnviado):
        ct.enviar(conn, cfg, arq, smtp_factory=lambda c: FakeSMTP())
    assert len(FakeSMTP.enviados) == 1
    ct.enviar(conn, cfg, arq, forcar=True, smtp_factory=lambda c: FakeSMTP())
    assert len(FakeSMTP.enviados) == 2
    reg = conn.execute("SELECT mes, destinatario, status, arquivos FROM envios_extrato").fetchall()
    assert len(reg) == 2 and reg[0]["status"] == "enviado" and "extrato-inter-2026-11.pdf:" in reg[0]["arquivos"]


def test_falha_smtp_registra_erro_e_permite_nova_tentativa(env):
    s, conn = env
    cfg = ct.ler_config(conn)
    arq = ct.gerar_arquivos(s, inter(s), "2026-11")
    with pytest.raises(InterError, match="falha ao enviar"):
        ct.enviar(conn, cfg, arq, smtp_factory=lambda c: FakeSMTP(falhar=True))
    assert not ct.ja_enviado(conn, "2026-11")  # erro não conta como enviado
    ct.enviar(conn, cfg, arq, smtp_factory=lambda c: FakeSMTP())
    assert ct.ja_enviado(conn, "2026-11")


def test_config_incompleta_e_validacoes(env):
    s, conn = env
    arq = ct.gerar_arquivos(s, inter(s), "2026-11")
    with pytest.raises(ct.ConfigIncompleta, match="smtp_host"):
        ct.enviar(conn, {**ct.ler_config(conn), "smtp_host": ""}, arq)
    keyring.delete_password(ct.SERVICO_SMTP, "dono@exemplo.com")
    with pytest.raises(ct.ConfigIncompleta, match="Keychain"):
        ct.enviar(conn, ct.ler_config(conn), arq)
    for ruim in ("sem-arroba", "a@b", "x@y.com\nBcc: invasor@mal.com", "a b@c.com"):
        with pytest.raises(ValueError):
            ct.salvar_config(conn, "email_contabilidade", ruim)
    with pytest.raises(ValueError):
        ct.salvar_config(conn, "modo_extrato", "talvez")
    with pytest.raises(ValueError):
        ct.salvar_config(conn, "smtp_porta", "25")


def test_smtp_usa_tls_verificado(monkeypatch):
    chamadas = []

    class S:
        def __init__(self, *a, **k):
            chamadas.append(("smtp", a, k))

        def starttls(self, context=None):
            chamadas.append(("starttls", context.verify_mode, context.check_hostname))

    monkeypatch.setattr(ct.smtplib, "SMTP", S)
    monkeypatch.setattr(ct.smtplib, "SMTP_SSL", lambda *a, **k: chamadas.append(("ssl", k["context"].verify_mode)))
    ct._smtp({"smtp_host": "h", "smtp_porta": "587"})
    ct._smtp({"smtp_host": "h", "smtp_porta": "465"})
    import ssl
    assert ("starttls", ssl.CERT_REQUIRED, True) in chamadas and ("ssl", ssl.CERT_REQUIRED) in chamadas


# --- CLI / agendamento ------------------------------------------------------
@pytest.fixture
def cli_env(env, monkeypatch, tmp_path):
    s, conn = env
    avisos = []
    monkeypatch.setattr(cli, "load_settings", lambda: s)
    monkeypatch.setattr(cli, "_cliente", lambda _s: inter(s))
    monkeypatch.setattr(entrada, "avisar", avisos.append)
    monkeypatch.setattr(ct, "_smtp", lambda cfg: FakeSMTP())
    from pathlib import Path
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return s, conn, avisos


def test_agendado_em_modo_rascunho_gera_avisa_e_nao_envia(cli_env):
    s, conn, avisos = cli_env
    assert cli.main(["x", "extrato-mensal", "2026-11", "--agendado"]) == 0
    assert FakeSMTP.enviados == [] and avisos == ["Extrato do mês gerado. Revise e envie à contabilidade."]
    assert (s.home / "extratos" / "2026-11" / "extrato-inter-2026-11.pdf").exists()


def test_agendado_em_modo_automatico_envia_uma_vez(cli_env):
    s, conn, avisos = cli_env
    ct.salvar_config(conn, "modo_extrato", "automatico")
    assert cli.main(["x", "extrato-mensal", "2026-11", "--agendado"]) == 0
    assert cli.main(["x", "extrato-mensal", "2026-11", "--agendado"]) == 0  # segunda execução: já enviado
    assert len(FakeSMTP.enviados) == 1 and avisos == ["Extrato do mês enviado à contabilidade."]


def test_manual_exige_confirmacao_digitada(cli_env, monkeypatch):
    s, conn, _ = cli_env
    monkeypatch.setattr("builtins.input", lambda _: "nao")
    assert cli.main(["x", "extrato-mensal", "2026-11"]) == 1 and FakeSMTP.enviados == []
    monkeypatch.setattr("builtins.input", lambda _: "ENVIAR")
    assert cli.main(["x", "extrato-mensal", "2026-11"]) == 0 and len(FakeSMTP.enviados) == 1


def test_falha_na_geracao_agendada_avisa(cli_env, monkeypatch):
    s, conn, avisos = cli_env
    monkeypatch.setattr(cli, "_cliente", lambda _s: inter(s, lambda r: httpx.Response(503, text="fora")))
    assert cli.main(["x", "extrato-mensal", "2026-11", "--agendado"]) == 1
    assert avisos == ["Falha ao gerar o extrato mensal. Veja o log em PagamentosInter."]


def test_comandos_novos_passam_pelo_despachador(cli_env, monkeypatch):
    s, conn, _ = cli_env
    assert cli.main(["x", "contabilidade-email", "novo@exemplo.com.br"]) == 0
    assert ct.ler_config(conn)["email_contabilidade"] == "novo@exemplo.com.br"
    assert cli.main(["x", "contabilidade-email", "invalido"]) == 1
    assert cli.main(["x", "extrato-estrutura", "2026-11"]) == 0
    assert cli.main(["x", "agente-extrato"]) == 0  # fora do macOS: só grava o plist
    from pathlib import Path
    import plistlib
    plist = Path.home() / "Library" / "LaunchAgents" / "br.inter-integra.extrato-mensal.plist"
    d = plistlib.loads(plist.read_bytes())
    assert d["StartCalendarInterval"] == {"Day": 1, "Hour": 8, "Minute": 17}
    assert d["ProgramArguments"][-2:] == ["extrato-mensal", "--agendado"]


def test_bcc_recebe_a_copia_mas_nao_aparece_no_que_sai(env):
    """Usa o send_message real do smtplib e captura o que iria para o servidor."""
    import smtplib
    s, conn = env
    arq = ct.gerar_arquivos(s, inter(s), "2026-11")
    msg = ct.montar_email(ct.ler_config(conn), arq)
    capturado = {}

    class Captura(smtplib.SMTP):
        def ehlo_or_helo_if_needed(self):  # sem servidor real
            pass

        def sendmail(self, de, para, texto, *a, **k):
            capturado.update(de=de, para=para, texto=texto)

    Captura().send_message(msg)
    assert set(capturado["para"]) == {"contador@exemplo.com.br", "dono@exemplo.com"}  # cópia entregue
    cabecalhos = capturado["texto"].split(b"\r\n\r\n")[0].decode()
    assert "Bcc" not in cabecalhos  # mas o contador não vê que houve cópia
    assert "Disposition-Notification-To" in cabecalhos


def test_endereco_da_contabilidade_nao_esta_no_codigo():
    """O e-mail real da contabilidade fica só na configuração local, nunca no repositório."""
    from pathlib import Path
    raiz = Path(__file__).resolve().parent.parent
    for arq in list(raiz.rglob("*.py")) + list(raiz.rglob("*.md")) + list(raiz.rglob("*.html")):
        assert ("valor" + "est") not in arq.read_text(encoding="utf-8", errors="ignore").lower(), arq


def test_rotina_mensal_configura_tudo_e_liga_o_agente(cli_env, monkeypatch):
    s, conn, _ = cli_env
    respostas = iter(["contador@exemplo.com.br", "dono@gmail.com", "", "", "", ""])  # Enter = usa o padrão
    monkeypatch.setattr("builtins.input", lambda _: next(respostas))
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: "abcd efgh ijkl mnop")
    chamadas = []

    class R:
        def __init__(self, rc=0):
            self.returncode, self.stderr = rc, ""

    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: chamadas.append(cmd) or R())
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    with conn:
        conn.execute("DELETE FROM config WHERE chave != 'teto_centavos'")  # começa sem configuração
    assert cli.main(["x", "rotina-mensal"]) == 0
    cfg = ct.ler_config(conn)
    assert cfg["smtp_host"] == "smtp.gmail.com" and cfg["smtp_porta"] == "587" and cfg["modo_extrato"] == "automatico"
    assert cfg["smtp_usuario"] == "dono@gmail.com" == cfg["email_remetente"]
    assert keyring.get_password(ct.SERVICO_SMTP, "dono@gmail.com") == "abcdefghijklmnop"  # sem espaços
    assert [c[:2] for c in chamadas] == [["launchctl", "bootout"], ["launchctl", "bootstrap"]]
