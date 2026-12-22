"""Faturas pendentes em lote (app/relatorios_bipagem.py: cargas_dos_bips): o mesmo resultado do
`carga_do_bip` bip a bip, mas em poucas consultas. SQLite em memória, dados fictícios.

Rodar:  python tests/test_bipagem_lote.py
"""

import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DATABASE_URL"] = "sqlite://"

from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import chave_cte, relatorios_bipagem as rb  # noqa: E402
from app.db import Base  # noqa: E402
from app.models import Bipagem, Carga  # noqa: E402

FILIAL = "20343618000161"
PARCEIRO = "99999999000199"
AGORA = datetime.datetime.utcnow().replace(microsecond=0)


def _chave(cnpj, numero, serie="1", modelo="57"):
    base = f"26{AGORA:%y%m}{cnpj}{modelo}{int(serie):03d}{numero:09d}1" + "12345678"
    return base + str(chave_cte.digito_verificador(base))


def _db():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    consultas = []
    event.listen(eng, "before_cursor_execute", lambda *a: consultas.append(a[2]))
    return sessionmaker(bind=eng)(), consultas


def _carga(db, cte, serie=None, **extra):
    db.add(Carga(id_cte=f"{FILIAL}:{cte}:{serie}", cte=cte, cnpj_filial=FILIAL, serie=serie,
                 cnpj_consignatario="11222333000144", consignatario="CLIENTE", remetente="LOJA", **extra))


def _bip(db, chave, filial, numero, serie, dias=1):
    db.add(Bipagem(chave=chave, finalidade="geral", cnpj_filial=filial, numero=numero, serie=serie,
                   bipado_em=AGORA - datetime.timedelta(days=dias)))


def _cenario():
    db, consultas = _db()
    _carga(db, "088375", "1")                                    # número com zeros à esquerda
    _carga(db, "500", "M")                                       # minuta
    _carga(db, "700", "2")                                       # série diferente da bipada
    _carga(db, "800", None)                                      # sem série no relatório
    _carga(db, "900", "1", cte_redespacho="4242")                # tem CT-e do parceiro
    _carga(db, "950", "1", notas_fiscais="12345,12346")          # para a NF digitada
    db.commit()
    bips = [
        _bip(db, _chave(FILIAL, 88375), FILIAL, 88375, "1"),                 # 1 acha pelo documento gravado
        _bip(db, _chave(FILIAL, 500, "99", "99"), FILIAL, 500, "M"),         # 2 minuta
        _bip(db, _chave(FILIAL, 700, "1"), FILIAL, 700, "1"),                # 3 série não confere: não acha
        _bip(db, _chave(FILIAL, 800), FILIAL, 800, "1"),                     # 4 carga sem série serve
        _bip(db, _chave(FILIAL, 900), None, None, None),                     # 5 documento gravado vazio: acha pela chave
        _bip(db, _chave(PARCEIRO, 4242), PARCEIRO, 4242, "1"),               # 6 chave do parceiro (redespacho)
        _bip(db, _chave("11222333000144", 4242), "11222333000144", 4242, "1"),  # 7 redespacho de outra raiz: não acha
        _bip(db, "lixo", FILIAL, 12, "1"),                                   # 8 chave inválida
        _bip(db, "12345", FILIAL, 950, "1"),                                 # 9 NF digitada
        _bip(db, _chave(FILIAL, 31), FILIAL, 31, "1"),                       # 10 fora da base
        _bip(db, "outra-chave-qualquer", FILIAL, 88375, "01"),               # 11 série "01" = "1" (documento gravado)
    ]
    db.commit()
    return db, consultas


def test_mesmo_resultado_do_carga_do_bip():
    db, _ = _cenario()
    todos = db.query(Bipagem).order_by(Bipagem.id).all()
    esperado = {b.id: rb.carga_do_bip(db, b) for b in todos}
    obtido = rb.cargas_dos_bips(db, todos)
    assert set(obtido) == set(esperado)
    for b in todos:
        a, o = esperado[b.id], obtido[b.id]
        assert (a.id if a else None) == (o.id if o else None), (b.chave, a and a.cte, o and o.cte)
    # confere que o cenário exercita acertos e erros
    achou = {b.id for b in todos if esperado[b.id]}
    assert 0 < len(achou) < len(todos), achou


def test_poucas_consultas_independente_da_quantidade_de_bips():
    db, consultas = _cenario()
    for i in range(300):  # muitos bips fora da base (o caso caro de antes)
        _bip(db, _chave(FILIAL, 10_000 + i), FILIAL, 10_000 + i, "1")
    db.commit()
    todos = db.query(Bipagem).all()
    consultas.clear()
    rb.cargas_dos_bips(db, todos)
    lote = len(consultas)
    consultas.clear()
    for b in todos:
        rb.carga_do_bip(db, b)
    assert lote <= 12, lote
    assert len(consultas) > 10 * lote, (lote, len(consultas))


def test_faturas_pendentes_agrupa_por_tomador():
    db, _ = _cenario()
    grupos = rb.faturas_pendentes(db)
    por_id = {g["id"]: g for g in grupos}
    assert por_id["11222333"]["quantidade"] >= 5  # os que acharam a carga do CLIENTE
    assert por_id[rb.SEM_TOMADOR]["quantidade"] >= 1  # os fora da base
    assert sum(g["quantidade"] for g in grupos) == db.query(Bipagem).count()
    # com escopo de empresa, só o que é visível
    so_cliente = rb.faturas_pendentes(db, {"CLIENTE"})
    assert [g["id"] for g in so_cliente] == ["11222333"]


def test_pendentes_leem_so_as_colunas_necessarias_do_cte():
    db, consultas = _cenario()
    todos = db.query(Bipagem).order_by(Bipagem.id).all()
    completo = rb.cargas_dos_bips(db, todos)
    db.expire_all()
    consultas.clear()
    leve = rb.cargas_dos_bips(db, todos, leve=True)
    sqls = [s for s in consultas if "FROM cargas" in s]
    assert sqls and not any(
        col in s for s in sqls for col in ("ocorrencia", "notas_fiscais", "endereco_consignatario", "destinatario")
    ), sqls
    # mesmas cargas e mesmos campos usados pela lista, sem consulta extra ao lê-los
    consultas.clear()
    for b in todos:
        a, o = completo[b.id], leve[b.id]
        assert (a.id if a else None) == (o.id if o else None)
        if o:
            assert (o.consignatario, o.cnpj_consignatario, o.remetente, o.serie) == (
                a.consignatario, a.cnpj_consignatario, a.remetente, a.serie)
    assert consultas == [], consultas
    # nem a conferência do escopo do analista (usa também o CNPJ do remetente)
    db.expire_all()
    leve = rb.cargas_dos_bips(db, todos, leve=True)
    consultas.clear()
    for carga in leve.values():
        rb.carga_visivel(carga, {"OUTRA EMPRESA"})
    assert consultas == [], consultas


def test_gerar_protocolo_continua_funcionando():
    db, _ = _cenario()
    p = rb.criar_protocolo_faturas(db, "11222333")
    assert p is not None and p.quantidade >= 5 and p.arquivo
    assert rb.faturas_pendentes(db)[0]["quantidade"] >= 1  # sobram os fora da base
    assert db.query(Bipagem).filter(Bipagem.protocolo_id == p.id).count() == p.quantidade


if __name__ == "__main__":
    for nome, fn in list(globals().items()):
        if nome.startswith("test_"):
            fn()
            print("ok:", nome)
