"""Lista de protocolos de faturas (app/relatorios_bipagem.py: protocolos_visiveis e
listar_protocolos): o mesmo resultado do cálculo antigo (todos os CT-e da empresa x todos os
bips protocolados), sem ler essas tabelas inteiras. SQLite em memória, dados fictícios.

Rodar:  python tests/test_protocolos_lista.py
"""

import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DATABASE_URL"] = "sqlite://"

from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import escopo, relatorios_bipagem as rb  # noqa: E402
from app.db import Base  # noqa: E402
from app.models import Bipagem, Carga, ProtocoloFatura  # noqa: E402

FILIAL = "20343618000161"
AGORA = datetime.datetime.utcnow().replace(microsecond=0)


def _cenario(qtd=130):
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    consultas = []
    event.listen(eng, "before_cursor_execute", lambda conn, cur, stmt, *a: consultas.append(stmt))
    db = sessionmaker(bind=eng)()
    for i in range(qtd):
        cliente = "CLIENTE A" if i % 2 == 0 else "CLIENTE B"
        numero = 900 + i if i % 10 == 0 else 100_000 + i
        cte = f"{numero:06d}" if i % 10 == 0 else str(numero)  # alguns com zeros à esquerda
        db.add(Carga(id_cte=f"{FILIAL}:{cte}", cte=cte, cnpj_filial=FILIAL, consignatario=cliente, remetente="LOJA"))
        p = ProtocoloFatura(tomador_id="x", tomador_nome=cliente, quantidade=2, arquivo=b"x" * 1000,
                            criado_em=AGORA - datetime.timedelta(minutes=i))
        db.add(p)
        db.flush()
        db.add(Bipagem(chave=f"k{i}a", finalidade="geral", cnpj_filial=FILIAL, numero=numero, serie="1", protocolo_id=p.id))
        db.add(Bipagem(chave=f"k{i}b", finalidade="geral", cnpj_filial=FILIAL, numero=numero + 500_000, serie="1",
                       protocolo_id=p.id))  # CT-e que não está na base
    # protocolo só com CT-e fora da base e bip pendente (sem protocolo) que não conta
    p = ProtocoloFatura(tomador_id="y", tomador_nome="FORA", quantidade=1, criado_em=AGORA + datetime.timedelta(minutes=1))
    db.add(p)
    db.flush()
    db.add(Bipagem(chave="kfora", finalidade="geral", cnpj_filial=FILIAL, numero=777_777, serie="1", protocolo_id=p.id))
    db.add(Bipagem(chave="kpend", finalidade="geral", cnpj_filial=FILIAL, numero=100_000, serie="1", protocolo_id=None))
    db.commit()
    return db, consultas


def _visiveis_antigo(db, empresas):
    """O cálculo de antes: todos os CT-e da empresa x todos os bips protocolados."""
    visiveis = escopo.ctes_visiveis(db, empresas)
    bips = db.query(Bipagem.protocolo_id, Bipagem.cnpj_filial, Bipagem.numero).filter(Bipagem.protocolo_id.isnot(None))
    return {pid for pid, filial, numero in bips if (filial, numero) in visiveis}


def _lista_antiga(db, empresas, limite=50):
    q = db.query(ProtocoloFatura)
    if empresas is not None:
        q = q.filter(ProtocoloFatura.id.in_(_visiveis_antigo(db, empresas) or {-1}))
    return [p.id for p in q.order_by(ProtocoloFatura.criado_em.desc()).limit(limite)]


def test_mesma_lista_do_calculo_antigo():
    db, _ = _cenario()
    for empresas in ({"CLIENTE A"}, {"CLIENTE B"}, {"CLIENTE A", "CLIENTE B"}, {"LOJA"}, {"NINGUEM"}, None):
        novo = [p.id for p in rb.listar_protocolos(db, empresas, 50)]
        assert novo == _lista_antiga(db, empresas), empresas
    # o cenário exercita lista cheia, parcial (>100 protocolos olhados) e vazia
    assert len(rb.listar_protocolos(db, {"CLIENTE A"}, 50)) == 50
    assert len(rb.listar_protocolos(db, {"NINGUEM"}, 50)) == 0


def test_visiveis_de_alguns_protocolos_igual_ao_antigo():
    db, _ = _cenario()
    todos = [i for (i,) in db.query(ProtocoloFatura.id)]
    for empresas in ({"CLIENTE A"}, {"CLIENTE B"}, {"NINGUEM"}):
        antigo = _visiveis_antigo(db, empresas)
        assert rb.protocolos_visiveis(db, empresas, todos) == antigo
        assert rb.protocolos_visiveis(db, empresas, todos[:7]) == antigo & set(todos[:7])
    assert rb.protocolos_visiveis(db, {"CLIENTE A"}, []) == set()


def test_lista_vem_sem_o_arquivo_e_nao_le_cargas_inteira():
    db, consultas = _cenario()
    consultas.clear()
    lista = rb.listar_protocolos(db, {"CLIENTE A"}, 50)
    db.expire_all()
    assert all("arquivo" not in p.__dict__ for p in lista)  # defer: arquivo não foi lido
    de_cargas = [s for s in consultas if "FROM cargas" in s]
    assert de_cargas and all(" IN " in s for s in de_cargas), de_cargas  # sempre filtrado pelos CT-e citados
    assert len(consultas) <= 12, len(consultas)


if __name__ == "__main__":
    for nome, fn in list(globals().items()):
        if nome.startswith("test_"):
            fn()
            print("ok:", nome)
