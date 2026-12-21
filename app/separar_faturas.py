"""Separar CTE / Fatura: bipa o conhecimento (o nosso ou o DACTE do parceiro)
e a tela diz em qual fatura carregada ele entrou, pra separar os papéis.

As faturas carregadas (PDF do GW, relatório de fatura "Modelo 10") e os CT-e
já bipados de cada uma ficam no banco (o mesmo dos protocolos) até alguém
finalizar a fatura -- assim outra pessoa continua de onde parou.

O bip daqui vale também como o bip da Emissão de Protocolo (tabela
`bipagens`): o CT-e fica pendente de protocolo e entra no controle de
comprovantes com a data do bip, sem precisar bipar de novo na outra tela.
"""
from __future__ import annotations

import datetime
import io
import json
import re
import threading

from sqlalchemy import Column, DateTime, Integer, String, Text, UniqueConstraint, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import chave_cte, escopo, relatorios_bipagem
from .db import Base, engine_da_tabela
from .models import Bipagem, Carga

BRASILIA = datetime.timezone(datetime.timedelta(hours=-3))


class SeparacaoFatura(Base):
    """Uma fatura carregada na tela, aberta até alguém clicar em Finalizar."""

    __tablename__ = "separacao_faturas"

    id = Column(Integer, primary_key=True)
    fatura = Column(String(20), nullable=False, index=True)  # "17295"
    ano = Column(String(4))
    cnpj_filial = Column(String(14), nullable=True)
    cnpj_cliente = Column(String(14), nullable=True)
    arquivo = Column(String(255))
    ctes = Column(Text, nullable=False)  # JSON: números sem zeros à esquerda
    criado_em = Column(DateTime)
    criado_por = Column(String(120))
    finalizada_em = Column(DateTime, nullable=True, index=True)
    finalizada_por = Column(String(120), nullable=True)


class SeparacaoCte(Base):
    """Um CT-e da fatura já bipado (separado)."""

    __tablename__ = "separacao_ctes"
    __table_args__ = (UniqueConstraint("fatura_id", "cte", name="uq_separacao_ctes_fatura_cte"),)

    id = Column(Integer, primary_key=True)
    fatura_id = Column(Integer, nullable=False, index=True)
    cte = Column(String(12), nullable=False)
    bipado_em = Column(DateTime)
    bipado_por = Column(String(120))


_TABELAS = [SeparacaoFatura.__table__, SeparacaoCte.__table__]
_tabelas_ok = False
_trava = threading.Lock()


def garantir_tabelas() -> None:
    """Cria as duas tabelas (uma vez por processo) -- na Vercel a subida do app
    pode não rodar o create_all."""
    global _tabelas_ok
    if _tabelas_ok:
        return
    with _trava:
        if not _tabelas_ok:
            Base.metadata.create_all(bind=engine_da_tabela(SeparacaoFatura.__tablename__), tables=_TABELAS)
            _tabelas_ok = True


def _agora() -> datetime.datetime:
    return datetime.datetime.now(BRASILIA).replace(tzinfo=None)


def _fmt_hora(d: datetime.datetime | None) -> str | None:
    return d.strftime("%d/%m/%Y %H:%M") if d else None


def _fatura_dict(f: SeparacaoFatura, separados: list[str], com_ctes: bool = True) -> dict:
    saida = {
        "id": f.id, "fatura": f.fatura, "ano": f.ano, "cnpj_filial": f.cnpj_filial,
        "cnpj_cliente": f.cnpj_cliente, "arquivo": f.arquivo,
        "criado_por": f.criado_por, "criado_em": _fmt_hora(f.criado_em),
        "separados": separados,
    }
    if com_ctes:
        saida["ctes"] = json.loads(f.ctes or "[]")
    return saida


def listar_abertas(db: Session, com_ctes: bool = True) -> list[dict]:
    """Faturas ainda não finalizadas, com os CT-e já bipados de cada uma."""
    garantir_tabelas()
    faturas = db.query(SeparacaoFatura).filter(SeparacaoFatura.finalizada_em.is_(None)).order_by(SeparacaoFatura.id).all()
    if not faturas:
        return []
    separados: dict[int, list[str]] = {f.id: [] for f in faturas}
    for fid, cte in db.query(SeparacaoCte.fatura_id, SeparacaoCte.cte).filter(SeparacaoCte.fatura_id.in_(list(separados))):
        separados[fid].append(cte)
    return [_fatura_dict(f, separados[f.id], com_ctes) for f in faturas]


def abrir_fatura(db: Session, dados: dict, quem: str) -> int:
    """Grava a fatura lida do PDF (ou atualiza a lista de CT-e, se a mesma
    fatura da mesma filial já está aberta -- os bips dela continuam)."""
    garantir_tabelas()
    ctes = [str(int(n)) for n in dados.get("ctes") or [] if str(n).isdigit() and int(n) > 0]
    ctes = list(dict.fromkeys(ctes))
    consulta = db.query(SeparacaoFatura).filter(
        SeparacaoFatura.finalizada_em.is_(None), SeparacaoFatura.fatura == str(dados["fatura"]))
    filial = dados.get("cnpj_filial")
    consulta = consulta.filter(SeparacaoFatura.cnpj_filial == filial) if filial else consulta.filter(
        SeparacaoFatura.cnpj_filial.is_(None))
    f = consulta.first()
    if f is None:
        # Fatura finalizada (às vezes por engano) carregada de novo: reabre a
        # mais recente, com os bips que já tinha, em vez de começar do zero.
        anterior = db.query(SeparacaoFatura).filter(
            SeparacaoFatura.fatura == str(dados["fatura"]),
            SeparacaoFatura.cnpj_filial == filial if filial else SeparacaoFatura.cnpj_filial.is_(None),
        ).order_by(SeparacaoFatura.id.desc()).first()
        if anterior is not None:
            f = anterior
            f.finalizada_em = f.finalizada_por = None
    if f is None:
        f = SeparacaoFatura(fatura=str(dados["fatura"]), cnpj_filial=filial, criado_em=_agora(), criado_por=quem[:120])
        db.add(f)
    f.ano = dados.get("ano")
    f.cnpj_cliente = dados.get("cnpj_cliente") or f.cnpj_cliente
    f.arquivo = (dados.get("arquivo") or f.arquivo or "")[:255]
    f.ctes = json.dumps(ctes)
    db.commit()
    return f.id


# ------------------------------------------------- bip da Emissão de Protocolo --

def _chave_do_bip(leitura: str | None, filial: str, numero: int, serie: str) -> str:
    """Chave gravada no bip: a lida, se é a do próprio CT-e; senão (DACTE do
    parceiro, que pode cobrir mais de um CT-e nosso, ou número digitado) uma
    chave que identifica o nosso documento -- o bip é achado pela filial +
    número + série, gravados em todo bip."""
    if leitura:
        try:
            dados = chave_cte.decodificar(leitura)
            if dados["modelo"] == chave_cte.MODELO_CTE and dados["cnpj_emitente"] == filial and int(dados["numero"]) == numero:
                return dados["chave"]
        except chave_cte.ChaveInvalida:
            pass
    return f"SEP:{filial}:{numero}:{serie or '-'}"[:44]


def registrar_bips(db: Session, itens: list[dict], empresas: set[str] | None) -> dict[tuple[str, int], dict]:
    """Grava o bip da Emissão de Protocolo de cada CT-e separado (se ainda não
    tem). `itens`: {filial, numero, leitura?, bipado_em_utc?}. Devolve, por
    (filial, número): {"bip": "novo" | "ja" | "fora"} (+ bipado_em/protocolo_id
    quando já tinha). Analista só grava bip de CT-e das empresas dele (como na
    Emissão de Protocolo)."""
    itens = [i for i in itens if i.get("filial") and i.get("numero")]
    if not itens:
        return {}
    filiais = {i["filial"] for i in itens}
    numeros = {int(i["numero"]) for i in itens}

    cargas: dict[tuple[str, int], Carga] = {}
    candidatos: set[str] = set()
    for n in numeros:
        candidatos |= relatorios_bipagem._candidatos_numero(n)
    lista = sorted(candidatos)
    for i in range(0, len(lista), relatorios_bipagem._TAMANHO_LOTE):
        for c in db.query(Carga).filter(Carga.cnpj_filial.in_(filiais), Carga.cte.in_(lista[i:i + relatorios_bipagem._TAMANHO_LOTE])):
            if not (c.cte or "").isdigit():
                continue
            k = (c.cnpj_filial, int(c.cte))
            # A fatura lista CT-e, não minuta (mesma numeração na filial).
            if k not in cargas or relatorios_bipagem.serie_normalizada(cargas[k].serie) == "M":
                cargas[k] = c

    existentes: dict[tuple[str, int], Bipagem] = {}
    lista_n = sorted(numeros)
    for i in range(0, len(lista_n), relatorios_bipagem._TAMANHO_LOTE):
        for b in (db.query(Bipagem)
                  .filter(Bipagem.cnpj_filial.in_(filiais), Bipagem.numero.in_(lista_n[i:i + relatorios_bipagem._TAMANHO_LOTE]))
                  .order_by(Bipagem.bipado_em.asc())):
            if relatorios_bipagem.serie_normalizada(b.serie) == "M":
                continue
            existentes.setdefault((b.cnpj_filial, b.numero), b)

    saida: dict[tuple[str, int], dict] = {}
    novos: list[Bipagem] = []
    for item in itens:
        k = (item["filial"], int(item["numero"]))
        if k in saida:
            continue
        b = existentes.get(k)
        if b is not None:
            saida[k] = {"bip": "ja", "bipado_em": b.bipado_em.isoformat() + "Z" if b.bipado_em else None,
                        "protocolo_id": b.protocolo_id}
            continue
        carga = cargas.get(k)
        if not escopo.carga_visivel(carga, empresas):
            saida[k] = {"bip": "fora"}
            continue
        serie = (carga.serie if carga else "") or ""
        novo = Bipagem(chave=_chave_do_bip(item.get("leitura"), k[0], k[1], serie),
                       finalidade=relatorios_bipagem.FINALIDADE_GERAL, cnpj_filial=k[0], numero=k[1], serie=serie)
        if item.get("bipado_em_utc"):
            novo.bipado_em = item["bipado_em_utc"]
        novos.append(novo)
        saida[k] = {"bip": "novo"}
    if novos:
        db.add_all(novos)
        try:
            db.commit()
        except IntegrityError:
            # Mesma chave já gravada (bip feito agora na outra tela): um por um.
            db.rollback()
            for b in novos:
                copia = Bipagem(chave=b.chave, finalidade=b.finalidade, cnpj_filial=b.cnpj_filial,
                                numero=b.numero, serie=b.serie, bipado_em=b.bipado_em)
                db.add(copia)
                try:
                    db.commit()
                except IntegrityError:
                    db.rollback()
                    saida[(b.cnpj_filial, b.numero)] = {"bip": "ja"}
    return saida


def sincronizar_bips(db: Session, empresas: set[str] | None) -> int:
    """CT-e separados nas faturas abertas que ainda não têm o bip da Emissão de
    Protocolo (bipados antes de a separação gravar esse bip): grava com a data
    em que foram separados. Devolve quantos gravou."""
    garantir_tabelas()
    faturas = {f.id: f for f in db.query(SeparacaoFatura).filter(SeparacaoFatura.finalizada_em.is_(None))}
    if not faturas:
        return 0
    itens = []
    for fid, cte, quando in db.query(SeparacaoCte.fatura_id, SeparacaoCte.cte, SeparacaoCte.bipado_em).filter(
            SeparacaoCte.fatura_id.in_(list(faturas))):
        f = faturas[fid]
        if f.cnpj_filial and str(cte).isdigit():
            # Gravado no horário de Brasília; o bip guarda UTC.
            itens.append({"filial": f.cnpj_filial, "numero": int(cte),
                          "bipado_em_utc": quando + datetime.timedelta(hours=3) if quando else None})
    return sum(1 for r in registrar_bips(db, itens, empresas).values() if r["bip"] == "novo")


def marcar(db: Session, marcas: list[dict], quem: str, leitura: str | None = None,
           empresas: set[str] | None = None) -> list[dict]:
    """Marca CT-e como separados e grava o bip da Emissão de Protocolo de
    cada um. Para cada um diz se é novo ou quem já tinha bipado (outra pessoa
    pode estar bipando a mesma fatura)."""
    garantir_tabelas()
    pares = []
    for m in marcas:
        try:
            fid, cte = int(m.get("fatura_id")), str(int(str(m.get("cte"))))
        except (TypeError, ValueError):
            continue
        if (fid, cte) not in pares:
            pares.append((fid, cte))
    if not pares:
        return []
    abertas = {f.id for f in db.query(SeparacaoFatura.id).filter(
        SeparacaoFatura.id.in_({fid for fid, _ in pares}), SeparacaoFatura.finalizada_em.is_(None))}
    saida = []
    for fid, cte in pares:
        if fid not in abertas:
            saida.append({"fatura_id": fid, "cte": cte, "erro": "fatura finalizada"})
            continue
        ja = db.query(SeparacaoCte).filter(SeparacaoCte.fatura_id == fid, SeparacaoCte.cte == cte).first()
        if ja is None:
            db.add(SeparacaoCte(fatura_id=fid, cte=cte, bipado_em=_agora(), bipado_por=quem[:120]))
            try:
                db.commit()
                saida.append({"fatura_id": fid, "cte": cte, "novo": True})
                continue
            except IntegrityError:  # outra pessoa bipou no mesmo instante
                db.rollback()
                ja = db.query(SeparacaoCte).filter(SeparacaoCte.fatura_id == fid, SeparacaoCte.cte == cte).first()
        saida.append({"fatura_id": fid, "cte": cte, "novo": False,
                      "bipado_por": ja.bipado_por if ja else None, "bipado_em": _fmt_hora(ja.bipado_em) if ja else None})

    # O mesmo bip vale na Emissão de Protocolo.
    filial_da = {f.id: f.cnpj_filial for f in db.query(SeparacaoFatura).filter(
        SeparacaoFatura.id.in_({m["fatura_id"] for m in saida if not m.get("erro")}))}
    itens = [{"filial": filial_da.get(m["fatura_id"]), "numero": int(m["cte"]), "leitura": leitura}
             for m in saida if not m.get("erro")]
    bips = registrar_bips(db, itens, empresas)
    for m in saida:
        r = bips.get((filial_da.get(m["fatura_id"]), int(m["cte"])))
        if r:
            m["protocolo"] = r
    return saida


def finalizar(db: Session, fatura_id: int, quem: str) -> bool:
    garantir_tabelas()
    f = db.query(SeparacaoFatura).filter(SeparacaoFatura.id == fatura_id, SeparacaoFatura.finalizada_em.is_(None)).first()
    if f is None:
        return False
    f.finalizada_em, f.finalizada_por = _agora(), quem[:120]
    db.commit()
    return True


class FaturaIlegivel(ValueError):
    pass


_RE_CTE = re.compile(r"CTE\s*(\d{4,9})\s*/")
_RE_NUMERO = re.compile(r"\b(\d{6})/(\d{4})\b")
_RE_CNPJ = re.compile(r"CNPJ:\s*(\d{14})")
_RE_CNPJ_FMT = re.compile(r"\b(\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2})\b")


def ler_fatura_pdf(conteudo: bytes) -> dict:
    """Número da fatura, filial que emitiu, CNPJ do cliente (sacado) e os
    CT-e listados ("CTE 096047/1" -- o "/1" não é a série)."""
    from pypdf import PdfReader  # só esta tela usa

    try:
        leitor = PdfReader(io.BytesIO(conteudo))
        texto = "\n".join(p.extract_text() or "" for p in leitor.pages)
    except Exception as exc:  # PDF corrompido/protegido
        raise FaturaIlegivel("Não consegui abrir esse PDF.") from exc

    ctes = list(dict.fromkeys(str(int(n)) for n in _RE_CTE.findall(texto)))
    numero = _RE_NUMERO.search(texto)
    if not ctes or not numero:
        raise FaturaIlegivel("Esse PDF não parece uma fatura do GW (não achei o número nem os CT-e).")

    filial = _RE_CNPJ.search(texto)
    filial = filial.group(1) if filial else None
    # O CNPJ formatado da fatura é o do sacado ("Inscr. CGC") -- o da filial
    # vem sem pontuação no cabeçalho.
    sacado = next(
        (re.sub(r"\D", "", c) for c in _RE_CNPJ_FMT.findall(texto) if re.sub(r"\D", "", c) != filial),
        None,
    )
    return {
        "fatura": str(int(numero.group(1))),
        "ano": numero.group(2),
        "cnpj_filial": filial,
        "cnpj_cliente": sacado,
        "ctes": ctes,
    }


def _carga_dict(c: Carga, via: str) -> dict:
    return {
        "via": via,
        "cnpj_filial": c.cnpj_filial,
        "cte": str(int(c.cte)) if (c.cte or "").isdigit() else (c.cte or ""),
        "cte_fmt": c.cte,
        "serie": c.serie,
        "cte_parceiro": c.cte_redespacho,
        "notas_fiscais": c.notas_fiscais,
        "emissao": c.emissao,
        "destinatario": c.destinatario,
        "cidade_dest": c.cidade_dest,
        "uf_dest": c.uf_dest,
        "consignatario": c.consignatario,
    }


def _por_redespacho(db: Session, numero, raizes: set[str]) -> list[Carga]:
    """Todos os CT-e nossos com esse CT-e do parceiro (o mesmo DACTE do
    parceiro pode cobrir mais de um CT-e nosso, até em faturas diferentes)."""
    if not raizes:
        return []
    return [
        c for c in db.query(Carga).filter(Carga.cte_redespacho.in_(relatorios_bipagem._candidatos_numero(numero)))
        if (c.cnpj_consignatario or "")[:8] in raizes
    ]


def detalhes_fatura(db: Session, cnpj_filial: str | None, ctes: list[str],
                    empresas: set[str] | None) -> dict[str, dict]:
    """CT-e do parceiro, NF e destino de cada CT-e da fatura, pra lista dos
    que faltam separar. Chave = nº do CT-e sem zeros à esquerda."""
    numeros = [int(n) for n in ctes if str(n).isdigit() and int(n) > 0]
    saida: dict[str, dict] = {}
    passo = relatorios_bipagem._TAMANHO_LOTE // 5  # ~5 variações por número
    for i in range(0, len(numeros), passo):
        candidatos: set[str] = set()
        for n in numeros[i:i + passo]:
            candidatos |= relatorios_bipagem._candidatos_numero(n)
        consulta = db.query(Carga).filter(Carga.cte.in_(candidatos))
        if cnpj_filial:
            consulta = consulta.filter(Carga.cnpj_filial == cnpj_filial)
        for c in consulta:
            if not (c.cte or "").isdigit() or not escopo.carga_visivel(c, empresas):
                continue
            saida.setdefault(str(int(c.cte)), _carga_dict(c, "nosso"))
    return saida


def consultar(db: Session, leitura: str, raizes_clientes: set[str], filiais: set[str],
              empresas: set[str] | None) -> dict:
    """CT-e nossos que o documento bipado representa.

    - Chave/QR Code do nosso CT-e: ele mesmo (mesmo que ainda não esteja na
      base -- a filial e o número saem da chave).
    - Chave do DACTE do parceiro: todos os CT-e nossos com esse redespacho e
      tomador da mesma raiz do emitente.
    - Número digitado: CT-e nosso (das filiais das faturas carregadas), CT-e
      do parceiro (dos clientes delas) e NF.
    """
    texto = (leitura or "").strip()
    achados: list[tuple[Carga, str]] = []
    resposta: dict = {"ok": True, "leitura": texto}

    if re.fullmatch(r"\d{1,9}", texto) and int(texto) > 0:
        numero = int(texto)
        resposta["digitado"] = str(numero)
        if filiais:
            achados += [(c, "nosso") for c in db.query(Carga).filter(
                Carga.cnpj_filial.in_(filiais), Carga.cte.in_(relatorios_bipagem._candidatos_numero(numero)))]
        achados += [(c, "parceiro") for c in _por_redespacho(db, numero, raizes_clientes)]
        achados += [(c, "nf") for c in relatorios_bipagem.buscar_por_nf(db, numero)]
    else:
        try:
            dados = chave_cte.decodificar(texto)
        except chave_cte.ChaveInvalida as exc:
            return {"ok": False, "leitura": texto, "erro": str(exc)}
        resposta.update({
            "modelo": dados["modelo"],
            "cnpj_emitente": dados["cnpj_emitente"],
            "cnpj_emitente_fmt": dados["cnpj_emitente_fmt"],
            "numero": str(dados["numero"]),
        })
        if dados["modelo"] == chave_cte.MODELO_NFE:
            achados += [(c, "nf") for c in relatorios_bipagem.buscar_por_nf(db, dados["numero"], dados["cnpj_emitente"])]
        else:
            carga = relatorios_bipagem.buscar_carga(db, dados)
            if carga:
                achados.append((carga, "nosso"))
            elif dados["modelo"] != chave_cte.MODELO_MINUTA:
                achados += [(c, "parceiro") for c in _por_redespacho(db, dados["numero"], {dados["cnpj_emitente"][:8]})]

    vistos: set[int] = set()
    ctes = []
    for c, via in achados:
        if c.id in vistos or not escopo.carga_visivel(c, empresas):
            continue
        vistos.add(c.id)
        ctes.append(_carga_dict(c, via))
    resposta["ctes"] = ctes

    # Em que faturas da separação (abertas ou já finalizadas) esses CT-e estão
    # -- pra dizer "está na fatura X, finalizada" quando não está nas da tela.
    pares = {(c["cnpj_filial"], c["cte"]) for c in ctes if c.get("cnpj_filial") and str(c.get("cte")).isdigit()}
    if resposta.get("modelo") == chave_cte.MODELO_CTE:
        pares.add((resposta["cnpj_emitente"], str(int(resposta["numero"]))))
    if resposta.get("digitado"):
        pares |= {(f, resposta["digitado"]) for f in filiais}
    resposta["na_separacao"] = faturas_com_ctes(db, pares)
    return resposta


def faturas_com_ctes(db: Session, pares: set[tuple[str, str]]) -> list[dict]:
    """Faturas da separação (abertas ou finalizadas, as 20 mais recentes) que
    têm algum dos CT-e (filial, número sem zeros)."""
    if not pares:
        return []
    garantir_tabelas()
    filiais = {f for f, _ in pares}
    # Filtra no banco (a lista de CT-e é JSON '["96047", ...]'): só vêm as faturas que têm o número.
    contem = or_(*[SeparacaoFatura.ctes.like(f'%"{n}"%') for n in sorted({n for _, n in pares})[:20]])
    saida = []
    for f in (db.query(SeparacaoFatura).filter(SeparacaoFatura.cnpj_filial.in_(filiais), contem)
              .order_by(SeparacaoFatura.id.desc()).limit(20)):
        ctes = set(json.loads(f.ctes or "[]"))
        achados = sorted(n for filial, n in pares if filial == f.cnpj_filial and n in ctes)
        if achados:
            saida.append({
                "id": f.id, "fatura": f.fatura, "ano": f.ano, "ctes": achados,
                "aberta": f.finalizada_em is None,
                "finalizada_em": _fmt_hora(f.finalizada_em), "finalizada_por": f.finalizada_por,
            })
    return saida
