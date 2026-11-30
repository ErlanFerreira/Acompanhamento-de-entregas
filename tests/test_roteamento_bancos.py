"""Roteamento dos bancos: cada função (usuários, comprovantes, protocolos, painel, histórico,
emissão, agendamento, consultas) pode ter o próprio banco; sem a variável a tabela fica onde
estava. Usa arquivos SQLite, cada cenário num processo novo (app/db.py lê as variáveis ao
importar). Dados fictícios.

Rodar:  python tests/test_roteamento_bancos.py
"""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

VARIAVEIS = {
    "DATABASE_URL": "principal", "CONSULTAS_DATABASE_URL": "consultas", "USUARIOS_DATABASE_URL": "usuarios",
    "COMPROVANTES_DATABASE_URL": "comprovantes", "PROTOCOLOS_DATABASE_URL": "protocolos",
    "EMISSAO_DATABASE_URL": "emissao", "PAINEL_DATABASE_URL": "painel", "HISTORICO_DATABASE_URL": "historico",
    "AGENDAMENTO_DATABASE_URL": "agendamento", "BIP_DATABASE_URL": "bip", "GDC_DATABASE_URL": "gdc",
}

CODIGO = """
import sys
sys.path.insert(0, sys.argv[1])
from app import agendamento, painel_snapshot  # registra as tabelas
from app.models import Carga, Usuario
from app.seed import init_db_and_seed
from app.db import SessionLocal

init_db_and_seed()
agendamento.preparar_tabelas()
s = SessionLocal()
s.add(Usuario(nome="Ana", login="ana", senha_hash="x", empresas="[]"))
s.add(Carga(id_cte="1:1", cte="1", cnpj_filial="1"))
s.commit()
print("RESULTADO:ok")
"""

# Onde cada tabela deve parar quando TODOS os bancos existem.
ESPERADO = {
    "principal": {"cargas", "meta"},
    "consultas": {"consulta_jobs", "consulta_itens"},
    "usuarios": {"usuarios", "tentativas_login"},
    "comprovantes": {"bipagens", "tratativas_comprovante"},
    "protocolos": {"protocolos_fatura"},
    "emissao": {"emissoes_cte", "emissao_robos"},
    "painel": {"painel_snapshots"},
    "historico": {"historico_dia", "historico_tomador"},
    "agendamento": {"agendamentos_entrega"},
}


def _tabelas(arquivo):
    if not os.path.exists(arquivo):
        return set()
    con = sqlite3.connect(arquivo)
    try:
        return {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
    finally:
        con.close()


def _env(pasta, ligados):
    env = {k: v for k, v in os.environ.items() if k not in VARIAVEIS}
    for var, nome in VARIAVEIS.items():
        env[var] = ("sqlite:///" + os.path.join(pasta, nome + ".db").replace("\\", "/")) if var in ligados or var == "DATABASE_URL" else ""
    return env


def _rodar(pasta, ligados):
    r = subprocess.run([sys.executable, "-I", "-c", CODIGO, RAIZ], env=_env(pasta, ligados), capture_output=True,
                       text=True, cwd=RAIZ, timeout=180)
    assert "RESULTADO:ok" in r.stdout, r.stdout[-800:] + r.stderr[-1500:]
    return {nome: _tabelas(os.path.join(pasta, nome + ".db")) for nome in ESPERADO}


def test_um_banco_por_funcao():
    with tempfile.TemporaryDirectory() as pasta:
        todos = {v for v in VARIAVEIS if v not in ("BIP_DATABASE_URL", "GDC_DATABASE_URL")}
        achado = _rodar(pasta, todos)
        for nome, tabelas in ESPERADO.items():
            assert tabelas <= achado[nome], (nome, achado[nome])
            outras = set().union(*(t for n, t in ESPERADO.items() if n != nome))
            assert not (outras & achado[nome]), (nome, outras & achado[nome])


def test_sem_nenhuma_variavel_nova_tudo_fica_como_antes_no_principal():
    with tempfile.TemporaryDirectory() as pasta:
        achado = _rodar(pasta, set())
        tudo = set().union(*ESPERADO.values())
        assert tudo <= achado["principal"]
        assert all(not achado[n] for n in ESPERADO if n != "principal")


def test_reserva_dos_bancos_sem_projeto_proprio_e_o_banco_das_consultas():
    """Com só o banco das consultas: login, tratativas, emissão e agendamento ficam nele; o
    resto (bips, protocolos, painel, histórico) continua no principal."""
    with tempfile.TemporaryDirectory() as pasta:
        achado = _rodar(pasta, {"CONSULTAS_DATABASE_URL"})
        assert {"consulta_jobs", "usuarios", "tentativas_login", "tratativas_comprovante", "emissoes_cte",
                "agendamentos_entrega"} <= achado["consultas"]
        assert {"cargas", "bipagens", "protocolos_fatura", "painel_snapshots", "historico_dia"} <= achado["principal"]


def test_nome_antigo_bip_database_url_ainda_vale_para_bips_e_protocolos():
    with tempfile.TemporaryDirectory() as pasta:
        achado = _rodar(pasta, {"CONSULTAS_DATABASE_URL", "BIP_DATABASE_URL"})
        assert {"bipagens", "protocolos_fatura"} <= _tabelas(os.path.join(pasta, "bip.db"))
        assert "tratativas_comprovante" in achado["consultas"]  # as tratativas não iam pro banco dos bips
        assert not ({"bipagens", "protocolos_fatura"} & (achado["principal"] | achado["consultas"]))


def test_copia_do_login_e_do_agendamento_para_os_bancos_novos():
    """scripts/migrar_banco_antigo.py: ANTIGO = banco das consultas (onde o login estava),
    USUARIOS/AGENDAMENTO = os bancos novos. Copia com o mesmo id e sem duplicar."""
    with tempfile.TemporaryDirectory() as pasta:
        _rodar(pasta, {"CONSULTAS_DATABASE_URL"})  # estado de hoje
        consultas = os.path.join(pasta, "consultas.db")
        con = sqlite3.connect(consultas)
        con.execute("update usuarios set id = 7 where login = 'ana'")
        con.execute(
            "insert into agendamentos_entrega (id, nf, cnpj_emitente, emitente, cliente, cidade, uf, telefone, telefones, "
            "contato, observacao_nf, situacao, anotacao, envios, criado_em, criado_por) values "
            "(5, '123', '', '', 'Loja', '', '', '', '[]', '', '', 'a_enviar', '', 0, '2026-11-01 10:00:00', 'ana')"
        )
        con.commit()
        con.close()
        env = _env(pasta, {"CONSULTAS_DATABASE_URL", "USUARIOS_DATABASE_URL", "AGENDAMENTO_DATABASE_URL"})
        env["ANTIGO_DATABASE_URL"] = env["CONSULTAS_DATABASE_URL"]
        for _ in range(2):
            r = subprocess.run([sys.executable, "-I", "scripts/migrar_banco_antigo.py", "--tabelas=usuarios,agendamentos_entrega"],
                               env=env, capture_output=True, text=True, cwd=RAIZ, timeout=180)
            assert r.returncode == 0, r.stdout[-800:] + r.stderr[-1500:]
        con = sqlite3.connect(os.path.join(pasta, "usuarios.db"))
        assert [r[0] for r in con.execute("select id from usuarios where login = 'ana'")] == [7]
        con.close()
        con = sqlite3.connect(os.path.join(pasta, "agendamento.db"))
        assert [r[0] for r in con.execute("select id from agendamentos_entrega")] == [5]
        con.close()


if __name__ == "__main__":
    for nome, fn in list(globals().items()):
        if nome.startswith("test_"):
            fn()
            print("ok:", nome)
