"""Separar por fatura: bipa o conhecimento (o nosso ou o DACTE do parceiro)
e a tela diz em qual fatura carregada ele entrou, pra separar os papéis.

Nada é gravado: as faturas (PDF do GW, relatório de fatura "Modelo 10") são
lidas na hora e ficam só na tela; o bip só consulta a base sincronizada.
"""
from __future__ import annotations

import io
import re

from sqlalchemy.orm import Session

from . import chave_cte, escopo, relatorios_bipagem
from .models import Carga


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
    return resposta
