import os

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, declarative_base, sessionmaker

from . import config


def _url(valor: str) -> str:
    return valor.replace("postgres://", "postgresql://", 1) if valor.startswith("postgres://") else valor


def _criar_engine(url: str, rotulo: str = "outro"):
    if url.startswith("sqlite"):
        args = {"check_same_thread": False}
    else:
        # Cada cursor soma o que devolve (ver app/medidor_banco.py e /uso-banco).
        from .medidor_banco import fabrica_de_cursor

        args = {"connect_timeout": 8, "cursor_factory": fabrica_de_cursor(rotulo)}
    return create_engine(url, connect_args=args, pool_pre_ping=True)


# Banco principal (DATABASE_URL): os CT-e sincronizados do GW (cargas), a data da
# última sincronização e os contadores (meta) e os e-mails do bot. Trocado por um
# projeto Neon novo em 27/10/2026, quando o anterior estourou a cota mensal de rede --
# os dados que ficaram no anterior são copiados com scripts/migrar_banco_antigo.py.
engine = _criar_engine(config.DATABASE_URL, "principal")

# Um banco (projeto Neon) por função: cada projeto gratuito tem a própria cota mensal de
# transferência de rede, então o que está num não disputa a cota dos outros -- e a função
# segue funcionando se outro banco ficar bloqueado. Todos são opcionais: sem a variável a
# tabela fica no banco "reserva" indicado abaixo (o que era antes de existir a variável),
# então dá pra ligar um banco de cada vez. Dados que já estão em outro banco: copie com o
# workflow "Migrar do banco antigo" ANTES de configurar a variável (docs/bancos_por_funcao.md).
_ENGINES: dict[str, object] = {_url(config.DATABASE_URL): engine}  # mesma URL = mesmo engine


def engine_opcional(variaveis: tuple[str, ...], rotulo: str, reserva):
    """Engine do banco apontado pela primeira variável de ambiente preenchida; se
    nenhuma estiver, a `reserva`. Duas variáveis com a mesma URL dividem o engine."""
    for nome in variaveis:
        url = _url(os.environ.get(nome, "").strip())
        if url:
            if url not in _ENGINES:
                _ENGINES[url] = _criar_engine(url, rotulo)
            return _ENGINES[url]
    return reserva


# Consultas de notas (CONSULTAS_DATABASE_URL). O nome "separado" ficou de quando era o
# único banco fora do principal: ele ainda é a reserva do login, das tratativas, da
# emissão e do agendamento enquanto cada um não tiver o seu.
engine_separado = engine_opcional(("CONSULTAS_DATABASE_URL",), "separado", engine)
engine_consultas = engine_separado  # nome antigo (scripts/run_consulta.py)

# Login e permissões dos analistas: o analista entra mesmo com o principal fora.
engine_usuarios = engine_opcional(("USUARIOS_DATABASE_URL",), "usuarios", engine_separado)
# Bips dos comprovantes e as tratativas (BIP_DATABASE_URL é o nome antigo dos bips).
engine_comprovantes = engine_opcional(("COMPROVANTES_DATABASE_URL", "BIP_DATABASE_URL"), "comprovantes", engine)
engine_tratativas = engine_opcional(("COMPROVANTES_DATABASE_URL",), "comprovantes", engine_separado)
engine_bip = engine_comprovantes  # nome antigo
# Protocolos de fatura gerados (com o arquivo de cada um).
engine_protocolos = engine_opcional(("PROTOCOLOS_DATABASE_URL", "BIP_DATABASE_URL"), "protocolos", engine)
# Pedidos de emissão de CT-e, sinal do robô do PC e fotos de cubagem.
engine_emissao = engine_opcional(("EMISSAO_DATABASE_URL",), "emissao", engine_separado)
# Painel pronto: a lista compactada de CT-e que o Painel e o Comprovantes leem a cada
# abertura -- a leitura mais frequente. Nada a copiar: a sincronização regrava.
engine_painel = engine_opcional(("PAINEL_DATABASE_URL",), "painel", engine)
# Fotos diárias do Histórico (a sincronização grava uma por dia).
engine_historico = engine_opcional(("HISTORICO_DATABASE_URL",), "historico", engine)
# Agendamento de entregas (metadata própria em app/agendamento.py).
engine_agendamento = engine_opcional(("AGENDAMENTO_DATABASE_URL",), "agendamento", engine_separado)
# (O Controle GDC tem GDC_DATABASE_URL, lida em app/gdc.py.)

# Em que banco mora cada tabela fora do principal. As que não estão aqui (cargas, meta,
# emails_processados...) ficam no principal.
_ENGINE_DA_TABELA = {
    "consulta_jobs": engine_separado,
    "consulta_itens": engine_separado,
    "usuarios": engine_usuarios,
    "tentativas_login": engine_usuarios,
    "tratativas_comprovante": engine_tratativas,
    "bipagens": engine_comprovantes,
    "protocolos_fatura": engine_protocolos,
    # Tela Separar CTE / Fatura (faturas abertas e CT-e já bipados nelas).
    "separacao_faturas": engine_protocolos,
    "separacao_ctes": engine_protocolos,
    "emissoes_cte": engine_emissao,
    "emissao_robos": engine_emissao,
    "emissao_leituras": engine_emissao,
    "painel_snapshots": engine_painel,
    "historico_dia": engine_historico,
    "historico_tomador": engine_historico,
    "agendamentos_entrega": engine_agendamento,
}
TABELAS_SEPARADAS = set(_ENGINE_DA_TABELA)
# O agendamento tem metadata e sessão próprias (não passa pela SessaoRoteada).
_TABELAS_FORA_DO_BASE = {"agendamentos_entrega"}


def engines_fora_do_principal() -> list:
    """Cada banco que não é o principal e guarda alguma tabela (sem repetir)."""
    achados: dict[int, object] = {}
    for eng in _ENGINE_DA_TABELA.values():
        if eng is not engine:
            achados.setdefault(id(eng), eng)
    return list(achados.values())


# Primeiro id das tabelas quando são criadas num banco novo -- os registros copiados do
# banco de onde elas saíram (ids pequenos) mantêm o id original sem colidir com os
# criados lá antes da cópia. Mantém válidos os cookies de sessão dos analistas, que
# guardam o id.
# Bips: ids internos (ninguém vê), começam altos pra não colidir com os copiados do
# principal. O número do protocolo segue de onde o principal parou (a cópia acerta a
# sequência) -- por isso não se gera protocolo durante a troca.
_PRIMEIRO_ID = {
    "usuarios": 1000,
    "tratativas_comprovante": 100_000,
    "bipagens": 10_000_000,
    "historico_dia": 1_000_000,
    "historico_tomador": 1_000_000,
}

_tabelas_separadas_ok = False


def garantir_tabelas_separadas() -> None:
    """Cria as tabelas dos bancos separados, uma vez por processo, na primeira vez
    que alguém as usa. A criação na subida do app (seed.py) pode não rodar
    (ex.: a função da Vercel sobe sem executar o lifespan)."""
    global _tabelas_separadas_ok
    if _tabelas_separadas_ok or not engines_fora_do_principal():
        return
    criar_tabelas_separadas()
    _tabelas_separadas_ok = True


def engine_da_tabela(nome: str):
    """Em qual banco a tabela mora."""
    return _ENGINE_DA_TABELA.get(nome, engine)


def _tabelas_por_banco_separado() -> list[tuple]:
    """[(engine, [tabelas])] de cada banco fora do principal (vários podem ser o mesmo
    banco ou bancos diferentes)."""
    por_banco: dict[int, tuple] = {}
    for t in Base.metadata.sorted_tables:
        eng = engine_da_tabela(t.name)
        if t.name in TABELAS_SEPARADAS and t.name not in _TABELAS_FORA_DO_BASE and eng is not engine:
            por_banco.setdefault(id(eng), (eng, []))[1].append(t)
    return list(por_banco.values())


def criar_tabelas_separadas() -> None:
    for eng, tabelas in _tabelas_por_banco_separado():
        existentes = set(inspect(eng).get_table_names())
        Base.metadata.create_all(bind=eng, tables=tabelas)
        if eng.dialect.name != "postgresql":
            continue
        nomes = {t.name for t in tabelas}
        with eng.begin() as conn:
            for nome, inicio in _PRIMEIRO_ID.items():
                if nome in existentes or nome not in nomes:
                    continue  # já existia (a sequência já está andando) ou mora em outro banco
                conn.execute(text(f"ALTER SEQUENCE {nome}_id_seq RESTART WITH {inicio}"))


# Compatibilidade com o nome anterior.
garantir_tabelas_consulta = garantir_tabelas_separadas


class SessaoRoteada(Session):
    """Uma sessão só pro código inteiro: cada tabela vai pro banco da sua função e
    todo o resto pro principal."""

    def get_bind(self, mapper=None, clause=None, **kw):
        if mapper is not None:
            tabela = getattr(mapper, "local_table", None)
            if tabela is not None and tabela.name in TABELAS_SEPARADAS:
                destino = engine_da_tabela(tabela.name)
                if destino is not engine:
                    garantir_tabelas_separadas()
                    return destino
        return super().get_bind(mapper=mapper, clause=clause, **kw)


SessionLocal = sessionmaker(bind=engine, class_=SessaoRoteada, autoflush=False, autocommit=False)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
