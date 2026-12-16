"""Lista e acompanhamento das consultas de notas não podem carregar o .xlsx original
(`ConsultaJob.arquivo_original`, dezenas de KB por consulta): a tela consulta a lista a
cada 6 s enquanto há consulta em andamento. SQLite em memória, dados fictícios.

Rodar:  python tests/test_consultas_lista.py
"""

import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DATABASE_URL"] = "sqlite://"

from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import main  # noqa: E402
from app.db import Base  # noqa: E402
from app.models import ConsultaJob  # noqa: E402

ARQUIVO = b"x" * 50_000


def _db():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    consultas = []
    event.listen(eng, "before_cursor_execute", lambda *a: consultas.append(a[2]))
    db = sessionmaker(bind=eng)()
    agora = datetime.datetime.utcnow()
    db.add_all([
        ConsultaJob(nome_arquivo=f"planilha{i}.xlsx", status="concluido", total_itens=10, processados=10,
                    criado_em=agora - datetime.timedelta(hours=i), arquivo_original=ARQUIVO)
        for i in range(5)
    ])
    # um que o robô nunca iniciou (deve virar erro) e um que parou de responder
    db.add(ConsultaJob(nome_arquivo="fila.xlsx", status="pendente", criado_em=agora - datetime.timedelta(hours=2),
                       arquivo_original=ARQUIVO))
    db.add(ConsultaJob(nome_arquivo="parada.xlsx", status="processando", criado_em=agora - datetime.timedelta(hours=2),
                       ultimo_sinal=agora - datetime.timedelta(hours=1), arquivo_original=ARQUIVO))
    db.commit()
    db.expire_all()
    consultas.clear()
    return db, consultas


def _selects_de_jobs(consultas):
    return [s for s in consultas if "FROM consulta_jobs" in s]


def test_lista_nao_traz_o_arquivo_original():
    db, consultas = _db()
    corpo = main.api_consultas_list(db)
    assert len(corpo["jobs"]) == 7
    selects = _selects_de_jobs(consultas)
    assert selects and not any("arquivo_original" in s for s in selects), selects
    por_nome = {j["nome_arquivo"]: j for j in corpo["jobs"]}
    assert por_nome["fila.xlsx"]["status"] == "erro"      # expirou, como antes
    assert por_nome["parada.xlsx"]["status"] == "erro"
    assert por_nome["planilha0.xlsx"]["status"] == "concluido"


def test_acompanhamento_e_exclusao_nao_trazem_o_arquivo():
    db, consultas = _db()
    job_id = db.query(ConsultaJob.id).filter(ConsultaJob.nome_arquivo == "planilha1.xlsx").scalar()
    consultas.clear()
    corpo = main.api_consultas_status(job_id, db)
    assert corpo["nome_arquivo"] == "planilha1.xlsx" and corpo["status"] == "concluido"
    assert not any("arquivo_original" in s for s in _selects_de_jobs(consultas)), consultas
    consultas.clear()
    assert main.api_consultas_delete(job_id, db) == {"ok": True}
    assert not any("arquivo_original" in s for s in _selects_de_jobs(consultas) if s.lstrip().upper().startswith("SELECT"))
    assert db.query(ConsultaJob).filter(ConsultaJob.id == job_id).count() == 0


def test_o_arquivo_continua_disponivel_para_o_resultado():
    db, _ = _db()
    job = db.query(ConsultaJob).filter(ConsultaJob.nome_arquivo == "planilha2.xlsx").one()
    assert job.arquivo_original == ARQUIVO


if __name__ == "__main__":
    for nome, fn in list(globals().items()):
        if nome.startswith("test_"):
            fn()
            print("ok:", nome)
