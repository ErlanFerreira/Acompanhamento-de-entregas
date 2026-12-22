"""Relatórios gerados a partir da tela de Bipagem, preenchendo os modelos em
`app/modelos/` (cópias limpas das planilhas que o SAC já usava -- mantêm
logo, cores, fórmulas e layout de impressão):

- Controle de comprovantes (`controle_comprovantes.xlsx`): todos os CT-e do
  mês de um tomador; os bipados ganham a data do (primeiro) bip em
  "Data de Envio ao Financeiro/Arquivo" e viram "Recebido".
- Protocolo de envio de faturas (`protocolo_envio.xlsx`): lista "DACTE / NF"
  dos CT-e bipados, uma aba por filial + tomador (o recebedor).
"""

import copy
import datetime
import io
import re
import zipfile
from collections import Counter
from pathlib import Path

import openpyxl
from openpyxl.cell.cell import MergedCell
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.drawing.image import Image
from openpyxl.worksheet.pagebreak import Break
from openpyxl.formatting.formatting import ConditionalFormattingList
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session, defer, load_only

from . import chave_cte
from .escopo import carga_visivel, filtro_cargas
from .filiais import dados_filial, fmt_cnpj
from .models import Bipagem, Carga, ProtocoloFatura

MODELOS = Path(__file__).parent / "modelos"
# Brasília sem horário de verão (abolido em 2019) -- evita depender do
# pacote tzdata, que não vem no Windows.
FUSO_BR = datetime.timezone(datetime.timedelta(hours=-3))

# Um bip serve pros dois documentos. Registros antigos podem ter
# "comprovante"/"fatura" (quando as listas eram separadas) -- as consultas
# ignoram a finalidade.
FINALIDADE_GERAL = "geral"


def data_br(dt_utc: datetime.datetime) -> datetime.date:
    return dt_utc.replace(tzinfo=datetime.timezone.utc).astimezone(FUSO_BR).date()


def _serie_confere(carga: Carga, dados: dict) -> bool:
    # Série só vem se o relatório do GW tiver essa coluna. Minuta no GW é
    # série "M"; na chave impressa a série é numérica, então aceita os dois.
    if not carga.serie:
        return True
    serie = carga.serie.strip().upper()
    if dados["modelo"] == chave_cte.MODELO_MINUTA:
        return serie in ("M", dados["serie"])
    return serie == dados["serie"]


def _candidatos_numero(numero) -> set[str]:
    # No banco o número vem como no relatório do GW (ex: "088375", 6 dígitos
    # com zeros à esquerda); na chave são 9 dígitos -- testa as variações.
    return {str(numero)} | {str(numero).zfill(w) for w in range(6, 10)}


def _escolher_carga(cargas: list[Carga], dados: dict) -> Carga | None:
    # Os que têm série (e ela confere) antes dos sem série, gravados antes
    # do relatório trazer essa coluna.
    cargas = sorted(cargas, key=lambda c: c.serie is None)
    return next((c for c in cargas if _serie_confere(c, dados)), None)


def buscar_carga(db: Session, dados: dict) -> Carga | None:
    """Acha o CT-e/minuta da chave decodificada no banco -- mesma filial e
    número; havendo mais de um (CT-e e minuta com o mesmo número), a série
    decide quando o relatório a traz."""
    cargas = (
        db.query(Carga)
        .filter(Carga.cnpj_filial == dados["cnpj_emitente"], Carga.cte.in_(_candidatos_numero(dados["numero"])))
        .all()
    )
    return _escolher_carga(cargas, dados)


# Quantos números vão em cada `IN (...)` das buscas em lote (Postgres aceita 32 mil
# parâmetros por consulta; o SQLite dos testes, 32 mil desde a 3.32).
_TAMANHO_LOTE = 1500


def _em_blocos(valores: list[str]):
    for i in range(0, len(valores), _TAMANHO_LOTE):
        yield valores[i:i + _TAMANHO_LOTE]


# Colunas do CT-e que a lista de pendentes usa: achar o CT-e (filial, número, série), o
# tomador (nome e CNPJ), a visibilidade do analista (remetente) e o redespacho. Os campos
# grandes (ocorrência, notas fiscais, endereço, destinatário...) ficam de fora -- acessar
# um deles numa carga "leve" faria uma consulta extra por carga.
_COLUNAS_CARGA_LEVES = (
    Carga.id, Carga.cnpj_filial, Carga.cte, Carga.serie, Carga.emissao, Carga.remetente,
    Carga.consignatario, Carga.cnpj_consignatario, Carga.cnpj_remetente, Carga.cte_redespacho,
)


def _consulta_cargas(db: Session, leve: bool):
    q = db.query(Carga)
    return q.options(load_only(*_COLUNAS_CARGA_LEVES)) if leve else q


def buscar_cargas_em_lote(db: Session, lista_dados: list[dict], leve: bool = False) -> list[Carga | None]:
    """O mesmo resultado de `buscar_carga` para cada item da lista, mas em poucas
    consultas (uma por filial e bloco de 1.500 números) em vez de uma por item.
    Com `leve`, traz só as colunas de `_COLUNAS_CARGA_LEVES`."""
    por_filial: dict[str | None, set[str]] = {}
    for d in lista_dados:
        por_filial.setdefault(d["cnpj_emitente"], set()).update(_candidatos_numero(d["numero"]))
    achadas: dict[tuple, list[Carga]] = {}
    for filial, candidatos in por_filial.items():
        for bloco in _em_blocos(sorted(candidatos)):
            for c in _consulta_cargas(db, leve).filter(Carga.cnpj_filial == filial, Carga.cte.in_(bloco)):
                achadas.setdefault((c.cnpj_filial, c.cte), []).append(c)
    return [
        _escolher_carga(
            [c for cand in _candidatos_numero(d["numero"]) for c in achadas.get((d["cnpj_emitente"], cand), [])], d
        )
        for d in lista_dados
    ]


def serie_normalizada(serie: str | None) -> str | None:
    """Série comparável entre bip e CT-e: a minuta é "M" no GW e "99" na
    chave impressa."""
    s = str(serie or "").strip().upper()
    if not s:
        return None
    return "M" if s in ("M", "99") else s.lstrip("0") or "0"


def _buscar_por_redespacho(db: Session, dados: dict) -> Carga | None:
    """Chave do DACTE do PARCEIRO: o número dela é o "N. CT-e Redespacho" de
    um CT-e nosso, e o emitente (o parceiro) é o tomador desse CT-e -- a raiz
    do CNPJ precisa bater, pra não confundir parceiros diferentes que usam o
    mesmo número."""
    raiz_parceiro = dados["cnpj_emitente"][:8]
    cargas = [
        c for c in db.query(Carga).filter(Carga.cte_redespacho.in_(_candidatos_numero(dados["numero"])))
        if (c.cnpj_consignatario or "")[:8] == raiz_parceiro
    ]
    # Mais de um (número reaproveitado pelo parceiro em outro período): o
    # mais recente.
    cargas.sort(key=lambda c: c.emissao or "", reverse=True)
    return cargas[0] if cargas else None


def _buscar_por_redespacho_em_lote(db: Session, lista_dados: list[dict], leve: bool = False) -> list[Carga | None]:
    """O mesmo resultado de `_buscar_por_redespacho` para cada item, em poucas consultas."""
    candidatos: set[str] = set()
    for d in lista_dados:
        candidatos |= _candidatos_numero(d["numero"])
    achadas: dict[str, list[Carga]] = {}
    for bloco in _em_blocos(sorted(candidatos)):
        for c in _consulta_cargas(db, leve).filter(Carga.cte_redespacho.in_(bloco)):
            achadas.setdefault(c.cte_redespacho, []).append(c)
    resultado = []
    for d in lista_dados:
        raiz_parceiro = d["cnpj_emitente"][:8]
        cargas = [
            c for cand in _candidatos_numero(d["numero"]) for c in achadas.get(cand, [])
            if (c.cnpj_consignatario or "")[:8] == raiz_parceiro
        ]
        cargas.sort(key=lambda c: c.emissao or "", reverse=True)
        resultado.append(cargas[0] if cargas else None)
    return resultado


def _numeros_nf(texto: str | None) -> set[int]:
    """NFs da coluna "Notas" (ex: "589002,589003")."""
    return {int(t) for t in re.findall(r"\d+", texto or "")}


def buscar_por_nf(db: Session, numero: int, cnpj_emitente: str | None = None) -> list[Carga]:
    """CT-e/minutas nossos que transportaram a NF.

    Com o CNPJ do emitente da NF (vem na chave da DANFE), só os CT-e em que
    a raiz dele é a do remetente (ou do tomador) -- o mesmo número de NF
    existe em empresas diferentes. CT-e sincronizados antes de existir o
    CNPJ do remetente na base só entram se nenhum CT-e conferir."""
    cargas = [
        c for c in db.query(Carga).filter(Carga.notas_fiscais.like(f"%{numero}%"))
        if numero in _numeros_nf(c.notas_fiscais)
    ]
    if cnpj_emitente:
        raiz = cnpj_emitente[:8]
        conferem = [
            c for c in cargas
            if raiz in ((c.cnpj_remetente or "")[:8], (c.cnpj_consignatario or "")[:8])
        ]
        cargas = conferem or [c for c in cargas if not c.cnpj_remetente]
    cargas.sort(key=lambda c: c.emissao or "", reverse=True)
    return cargas


def _dados_do_nosso_documento(dados: dict, carga: Carga) -> dict:
    """Dados da leitura trocados pela identidade do NOSSO CT-e/minuta
    (filial, número, série, tipo) -- quando o que foi bipado é a chave de
    outro documento (DACTE do parceiro, DANFE) ou o número da NF."""
    minuta = serie_normalizada(carga.serie) == "M"
    modelo = chave_cte.MODELO_MINUTA if minuta else chave_cte.MODELO_CTE
    return {
        **dados,
        "cnpj_emitente": carga.cnpj_filial,
        "cnpj_emitente_fmt": fmt_cnpj(carga.cnpj_filial),
        "numero": int(carga.cte) if (carga.cte or "").isdigit() else dados.get("numero"),
        "serie": "M" if minuta else (carga.serie or ""),
        "modelo": modelo,
        "tipo": chave_cte.TIPOS[modelo],
    }


def _resolver_nf(db: Session, numero: int, cnpj_emitente: str | None, dados: dict) -> tuple[dict, Carga | None]:
    cargas = buscar_por_nf(db, numero, cnpj_emitente)
    base = {**dados, "via_nf": True, "nf_bipada": numero}
    if not cargas:
        return {**base, "nf_nao_encontrada": True}, None
    if len({c.id_cte for c in cargas}) > 1:
        # NF em mais de um CT-e (ou, sem a DANFE, de empresas diferentes) --
        # não dá pra escolher sozinho.
        base["nf_ambigua"] = [
            {"cte": c.cte, "serie": c.serie, "remetente": c.remetente, "emissao": c.emissao}
            for c in cargas[:8]
        ]
        return base, None
    carga = cargas[0]
    nossos = _dados_do_nosso_documento(base, carga)
    if not nossos.get("chave") or len(nossos["chave"]) != 44:
        # Número de NF digitado: não há chave -- o bip é identificado pela
        # NF + o nosso documento.
        nossos["chave"] = f"NF:{numero}:{carga.cnpj_filial}:{nossos['numero']}:{nossos['serie']}"
    return nossos, carga


def resolver_chave(db: Session, dados: dict) -> tuple[dict, Carga | None]:
    """Acha o NOSSO CT-e/minuta de uma chave bipada -- a nossa chave ou a do
    DACTE do parceiro (redespacho). Devolve os dados da chave já com a
    identidade do nosso documento (filial, número, série, tipo) e a carga.

    Bipada pela chave do parceiro, vem também `via_parceiro=True` e
    `cte_parceiro_bipado` (o número dele); `chave` continua sendo a chave
    lida, que identifica o bip."""
    if dados["modelo"] == chave_cte.MODELO_NFE:
        return _resolver_nf(db, dados["numero"], dados["cnpj_emitente"], dados)
    carga = buscar_carga(db, dados)
    if carga or dados["modelo"] == chave_cte.MODELO_MINUTA:
        return dados, carga
    carga = _buscar_por_redespacho(db, dados)
    if not carga:
        return dados, None
    nossos = _dados_do_nosso_documento(dados, carga)
    nossos.update({
        "via_parceiro": True,
        "cte_parceiro_bipado": dados["numero"],
        "cnpj_parceiro_fmt": dados["cnpj_emitente_fmt"],
    })
    return nossos, carga


def resolver_leitura(db: Session, leitura: str) -> tuple[dict, Carga | None]:
    """`resolver_chave` a partir do texto lido: chave de 44 dígitos (ou QR
    Code), ou só o número de uma NF digitado (até 9 dígitos). Levanta
    `ChaveInvalida` se não for nenhum dos dois."""
    texto = (leitura or "").strip()
    if re.fullmatch(r"\d{1,9}", texto) and int(texto) > 0:
        return _resolver_nf(db, int(texto), None, {"chave": None, "numero": int(texto)})
    return resolver_chave(db, chave_cte.decodificar(texto))


def carga_do_bip(db: Session, bip: Bipagem) -> Carga | None:
    """CT-e/minuta de um bip gravado: pela identidade do nosso documento
    (filial + número + série, gravada em todo bip); se o documento ainda não
    estava na base quando foi bipado, refaz a busca pela chave lida."""
    serie = serie_normalizada(bip.serie)
    minuta = serie == "M"
    carga = buscar_carga(db, {
        "cnpj_emitente": bip.cnpj_filial,
        "numero": bip.numero,
        "serie": "99" if minuta else (serie or ""),
        "modelo": chave_cte.MODELO_MINUTA if minuta else chave_cte.MODELO_CTE,
    })
    if carga:
        return carga
    try:
        return resolver_leitura(db, bip.chave)[1]
    except chave_cte.ChaveInvalida:
        return None


def cargas_dos_bips(db: Session, bips: list[Bipagem], leve: bool = False) -> dict[int, Carga | None]:
    """`carga_do_bip` de vários bips de uma vez, em poucas consultas (uma por filial
    em cada etapa) em vez de uma ou mais por bip. Mesmo resultado, mesma ordem de
    tentativas: documento gravado no bip; se não achar, a chave lida (nosso CT-e ou
    minuta pelos dados dela, depois o CT-e do parceiro pelo redespacho).
    Com `leve`, as cargas vêm só com as colunas de `_COLUNAS_CARGA_LEVES` (quem pede
    só olha tomador, remetente e série)."""
    bips = list(bips)

    def dados_do_bip(bip: Bipagem) -> dict:
        serie = serie_normalizada(bip.serie)
        minuta = serie == "M"
        return {
            "cnpj_emitente": bip.cnpj_filial,
            "numero": bip.numero,
            "serie": "99" if minuta else (serie or ""),
            "modelo": chave_cte.MODELO_MINUTA if minuta else chave_cte.MODELO_CTE,
        }

    achados = dict(zip((b.id for b in bips), buscar_cargas_em_lote(db, [dados_do_bip(b) for b in bips], leve)))

    # Os que o documento gravado não achou: refaz pela chave lida.
    pela_chave: list[tuple[Bipagem, dict]] = []
    for bip in bips:
        if achados[bip.id] is not None:
            continue
        texto = (bip.chave or "").strip()
        if re.fullmatch(r"\d{1,9}", texto) and int(texto) > 0:
            achados[bip.id] = resolver_leitura(db, bip.chave)[1]  # NF digitada: caminho de sempre (raro)
            continue
        try:
            dados = chave_cte.decodificar(texto)
        except chave_cte.ChaveInvalida:
            continue
        if dados["modelo"] == chave_cte.MODELO_NFE:
            achados[bip.id] = resolver_chave(db, dados)[1]  # DANFE: caminho de sempre (raro)
            continue
        pela_chave.append((bip, dados))

    if pela_chave:
        for (bip, _), carga in zip(pela_chave, buscar_cargas_em_lote(db, [d for _, d in pela_chave], leve)):
            achados[bip.id] = carga
        parceiro = [(b, d) for b, d in pela_chave if achados[b.id] is None and d["modelo"] != chave_cte.MODELO_MINUTA]
        if parceiro:
            for (bip, _), carga in zip(parceiro, _buscar_por_redespacho_em_lote(db, [d for _, d in parceiro], leve)):
                achados[bip.id] = carga
    return achados


def _data(iso: str | None):
    return datetime.date.fromisoformat(iso) if iso else None


def _int_se_numero(v):
    texto = str(v or "").strip()
    return int(texto) if texto.isdigit() else (texto or None)


def _salvar(wb) -> bytes:
    buffer = io.BytesIO()
    wb.save(buffer)
    return preservar_espacos(buffer.getvalue())


def preservar_espacos(xlsx: bytes) -> bytes:
    """O openpyxl grava trechos de rich text só com espaços (a linha da
    assinatura no rodapé do protocolo) como `<t>   </t>`, sem
    `xml:space="preserve"` -- o Excel lê isso como trecho vazio e acusa
    "Encontramos um problema em um conteúdo" ao abrir. Marca todos os `<t>`
    pra preservar os espaços."""
    entrada = zipfile.ZipFile(io.BytesIO(xlsx))
    saida_buffer = io.BytesIO()
    with zipfile.ZipFile(saida_buffer, "w", zipfile.ZIP_DEFLATED) as saida:
        for item in entrada.infolist():
            dados = entrada.read(item.filename)
            if item.filename.startswith("xl/worksheets/sheet") or item.filename == "xl/sharedStrings.xml":
                dados = dados.replace(b"<t>", b'<t xml:space="preserve">')
            saida.writestr(item, dados)
    return saida_buffer.getvalue()


# ------------------------------------------------ controle de comprovantes ----

_LINHA_INICIAL = 9
_NUM_COLUNAS = 18  # A..R


def gerar_controle_comprovantes(
    db: Session, tomador: str, ano: int, mes: int, responsavel: str, empresas: set[str] | None = None
) -> bytes:
    """`tomador` é o `id` de `tomadores_disponiveis`: raiz do CNPJ (8
    dígitos) ou "nome:<nome>" pra CT-e ainda sem CNPJ do tomador. Com
    `empresas` (analista), só entram os CT-e dessas empresas."""
    inicio = datetime.date(ano, mes, 1)
    fim = datetime.date(ano + (mes == 12), mes % 12 + 1, 1)
    if tomador.startswith(PREFIXO_TOMADOR_NOME):
        nome = tomador[len(PREFIXO_TOMADOR_NOME):]
        filtro_tomador = Carga.consignatario == nome
    else:
        # CT-e ainda sem CNPJ do tomador entram pelo nome, se for o mesmo
        # nome que esse CNPJ tem nos CT-e que já têm.
        nomes = [
            n for (n,) in db.query(Carga.consignatario)
            .filter(Carga.cnpj_consignatario.like(f"{tomador}%"))
            .distinct()
            if n
        ]
        filtro_tomador = or_(
            Carga.cnpj_consignatario.like(f"{tomador}%"),
            and_(Carga.cnpj_consignatario.is_(None), Carga.consignatario.in_(nomes)),
        )
    q = db.query(Carga).filter(
        filtro_tomador,
        Carga.emissao >= inicio.isoformat(),
        Carga.emissao < fim.isoformat(),
    )
    if empresas is not None:
        q = q.filter(filtro_cargas(empresas))
    cargas = q.order_by(Carga.emissao.asc(), Carga.cte.asc()).all()

    # Primeiro bip de cada CT-e. CT-e e minuta usam a mesma numeração na
    # mesma filial, então casa pela série também; CT-e sem série na base
    # (sincronizado antes dessa coluna) casa só por filial + número.
    bips_por_serie: dict[tuple[str, int, str | None], Bipagem] = {}
    bips_qualquer: dict[tuple[str, int], Bipagem] = {}
    filiais = {c.cnpj_filial for c in cargas}
    if filiais:
        for b in (
            db.query(Bipagem)
            .filter(Bipagem.cnpj_filial.in_(filiais))
            .order_by(Bipagem.bipado_em.asc())
        ):
            bips_por_serie.setdefault((b.cnpj_filial, b.numero, serie_normalizada(b.serie)), b)
            bips_qualquer.setdefault((b.cnpj_filial, b.numero), b)

    def bip_do_cte(carga: Carga, numero: int | None) -> Bipagem | None:
        serie = serie_normalizada(carga.serie)
        if serie is None:
            return bips_qualquer.get((carga.cnpj_filial, numero))
        return bips_por_serie.get((carga.cnpj_filial, numero, serie)) or bips_por_serie.get(
            (carga.cnpj_filial, numero, None)
        )

    wb = openpyxl.load_workbook(MODELOS / "controle_comprovantes.xlsx", rich_text=True)
    ws = wb.active
    ws["H4"] = inicio
    ws["H5"] = responsavel or None

    estilos = [ws.cell(row=_LINHA_INICIAL, column=c) for c in range(1, _NUM_COLUNAS + 1)]
    for i, carga in enumerate(cargas):
        r = _LINHA_INICIAL + i
        numero = int(carga.cte) if (carga.cte or "").isdigit() else None
        bip = bip_do_cte(carga, numero)
        valores = [
            carga.cte,
            carga.serie or (bip.serie if bip else None),
            carga.tipo_conhecimento,
            carga.filial or dados_filial(carga.cnpj_filial)["apelido"],
            _data(carga.emissao),
            _data(carga.previsao),
            fmt_cnpj(carga.cnpj_consignatario),
            carga.consignatario,
            carga.remetente,
            carga.destinatario,
            carga.cidade_dest,
            carga.uf_dest,
            carga.notas_fiscais,
            carga.cte_redespacho,
            data_br(bip.bipado_em) if bip else None,
            f'=IF(ISBLANK($O{r}), "Pendente", "Recebido")',
            None,
            None,
        ]
        for c, (valor, estilo) in enumerate(zip(valores, estilos), start=1):
            celula = ws.cell(row=r, column=c, value=valor)
            if r != _LINHA_INICIAL:
                celula.font = copy.copy(estilo.font)
                celula.border = copy.copy(estilo.border)
                celula.fill = copy.copy(estilo.fill)
                celula.alignment = copy.copy(estilo.alignment)
                celula.number_format = estilo.number_format

    ultima = _LINHA_INICIAL + max(len(cargas), 1) - 1
    ws.auto_filter.ref = f"A8:R{ultima}"

    # A formatação condicional do modelo (verde "Recebido" / vermelho
    # "Pendente") cobre um intervalo fixo -- refaz pro tamanho real.
    regras = [regra for cf in ws.conditional_formatting for regra in cf.rules]
    ws.conditional_formatting = ConditionalFormattingList()
    for regra in regras:
        texto = regra.text or ""
        regra.formula = [f'NOT(ISERROR(SEARCH("{texto}",P{_LINHA_INICIAL})))']
        ws.conditional_formatting.add(f"P{_LINHA_INICIAL}:P{ultima}", regra)

    return _salvar(wb)


PREFIXO_TOMADOR_NOME = "nome:"


def tomadores_disponiveis(db: Session, empresas: set[str] | None = None) -> list[dict]:
    """Tomadores com CT-e na base, pro seletor do controle mensal --
    agrupados pela raiz do CNPJ (matriz + filiais do parceiro). CT-e ainda
    sem CNPJ do tomador (sincronizados antes dessa coluna existir) entram
    pelo nome, com `id` "nome:<nome>". Com `empresas` (analista), só os
    tomadores de CT-e dessas empresas."""
    q = db.query(Carga.cnpj_consignatario, Carga.consignatario, func.count())
    if empresas is not None:
        q = q.filter(filtro_cargas(empresas))
    linhas = q.group_by(Carga.cnpj_consignatario, Carga.consignatario).all()
    grupos: dict[str, dict] = {}
    nomes_com_cnpj: set[str] = set()
    for cnpj, nome, total in linhas:
        if cnpj:
            raiz = cnpj[:8]
            g = grupos.setdefault(raiz, {"id": raiz, "cnpj_raiz": raiz, "nome": nome, "total": 0})
            g["total"] += total
            nomes_com_cnpj.add((nome or "").strip().upper())
    for cnpj, nome, total in linhas:
        nome_norm = (nome or "").strip().upper()
        if cnpj or not nome_norm or nome_norm in nomes_com_cnpj:
            continue
        chave = PREFIXO_TOMADOR_NOME + nome.strip()
        g = grupos.setdefault(chave, {"id": chave, "cnpj_raiz": None, "nome": nome.strip(), "total": 0})
        g["total"] += total
    return sorted(grupos.values(), key=lambda g: (g["nome"] or "").upper())


# ------------------------------------------------ protocolo de faturas ----

# O modelo é uma página (linhas 1 a 54, colunas A a E): cabeçalho do
# emitente, recebedor, 41 linhas de CT-e (10 a 50; a 51 é só um espaçador)
# com dois pares "DACTE / NF" -- colunas A (mesclada com B) / C e D / E -- e a
# declaração de recebimento com assinatura. Preenche o primeiro par de cima a
# baixo, depois o segundo. Cada posição: (linha, coluna do DACTE, coluna da NF).
_LINHAS_PROTOCOLO = range(10, 51)
_SLOTS_PROTOCOLO = [(r, 1, 3) for r in _LINHAS_PROTOCOLO] + [(r, 4, 5) for r in _LINHAS_PROTOCOLO]
# Cliente com mais CT-e do que cabe numa página continua na MESMA aba, numa
# página nova logo abaixo (cópia da página 1), com quebra de página entre
# elas.
_LINHAS_PAGINA = 54
_COLUNAS_PAGINA = 5  # A..E
# Escala fixa de impressão: o modelo vinha em "ajustar à largura" (~84% numa
# A4), mas com essa opção o Excel ignora as quebras de página manuais e a
# página 2 começaria no meio da 1. Em 82% cada página cabe inteira na A4.
_ESCALA_IMPRESSAO = 82
# Como o emitente aparece no modelo (que foi feito pra matriz).
_EMITENTE_MODELO = {
    "razao_social": "G. FREIRE BEZERRA DE MORAIS",
    "cnpj": "20.343.618/0001-61",
    "endereco": "R. Jose Jaime Coutinho Dias, 705 a 715 - Bairro Novo / Carpina",
}


def _substituir(celula, antigo: str, novo: str):
    valor = celula.value
    if isinstance(valor, CellRichText):
        # Monta blocos novos em vez de alterar os existentes: `copy_worksheet`
        # compartilha o mesmo objeto entre as abas copiadas.
        blocos = []
        for bloco in valor:
            if isinstance(bloco, TextBlock):
                texto = bloco.text.replace(antigo, novo)
                if texto:
                    blocos.append(TextBlock(copy.copy(bloco.font), texto))
            elif bloco:
                blocos.append(bloco.replace(antigo, novo))
        celula.value = CellRichText(blocos)
    elif isinstance(valor, str):
        celula.value = valor.replace(antigo, novo)


def _item_protocolo(carga: Carga | None, bip: Bipagem) -> dict:
    return {
        "cnpj_filial": carga.cnpj_filial if carga else bip.cnpj_filial,
        # DACTE Nº = conhecimento do parceiro; sem redespacho, o nosso.
        "dacte": _int_se_numero(carga.cte_redespacho) if carga and carga.cte_redespacho else bip.numero,
        "nf": _int_se_numero(carga.notas_fiscais) if carga else None,
        "tomador_cnpj": carga.cnpj_consignatario if carga else None,
        "tomador_nome": (carga.consignatario if carga else None) or "TOMADOR NÃO IDENTIFICADO",
        "tomador_endereco": carga.endereco_consignatario if carga else None,
        "tomador_cidade": carga.cidade_cons if carga else None,
    }


def _copiar_imagens(origem, destino):
    for img in origem._images:
        # `_data()` do openpyxl fecha o buffer da imagem depois de ler --
        # repõe um novo na original, senão o save falha ("closed file").
        dados = img._data()
        img.ref = io.BytesIO(dados)
        nova = Image(io.BytesIO(dados))
        nova.anchor = copy.deepcopy(img.anchor)
        nova.width, nova.height = img.width, img.height
        destino.add_image(nova)


def _copiar_pagina(ws, deslocamento: int) -> None:
    """Copia a página modelo (linhas 1.._LINHAS_PAGINA, ainda vazia) pra
    `deslocamento` linhas abaixo: valores, formatação, alturas, mesclagens e
    o logo."""
    for r in range(1, _LINHAS_PAGINA + 1):
        altura = ws.row_dimensions[r].height
        if altura is not None:
            ws.row_dimensions[r + deslocamento].height = altura
        for c in range(1, _COLUNAS_PAGINA + 1):
            origem = ws.cell(row=r, column=c)
            destino = ws.cell(row=r + deslocamento, column=c)
            if not isinstance(origem, MergedCell):
                destino.value = origem.value
            if origem.has_style:
                destino._style = copy.copy(origem._style)
    for faixa in list(ws.merged_cells.ranges):
        if faixa.max_row <= _LINHAS_PAGINA:
            ws.merge_cells(
                start_row=faixa.min_row + deslocamento, start_column=faixa.min_col,
                end_row=faixa.max_row + deslocamento, end_column=faixa.max_col,
            )
    for img in list(ws._images):
        if img.anchor._from.row >= _LINHAS_PAGINA:
            continue  # logo de uma página já copiada
        dados = img._data()
        img.ref = io.BytesIO(dados)  # `_data()` fecha o buffer (ver _copiar_imagens)
        nova = Image(io.BytesIO(dados))
        nova.anchor = copy.deepcopy(img.anchor)
        nova.anchor._from.row += deslocamento
        if getattr(nova.anchor, "to", None) is not None:
            nova.anchor.to.row += deslocamento
        nova.width, nova.height = img.width, img.height
        ws.add_image(nova)


def _preparar_paginas(ws, paginas: int) -> None:
    """Acrescenta as páginas 2.. na aba e ajusta a impressão: área A:E, uma
    quebra de página por página, escala fixa."""
    for k in range(1, paginas):
        _copiar_pagina(ws, k * _LINHAS_PAGINA)
        ws.row_breaks.append(Break(id=k * _LINHAS_PAGINA))
    ws.print_area = f"A1:E{paginas * _LINHAS_PAGINA}"
    if ws.sheet_properties.pageSetUpPr is not None:
        ws.sheet_properties.pageSetUpPr.fitToPage = False
    ws.page_setup.scale = _ESCALA_IMPRESSAO


def _titulo_aba(nome: str, usados: set[str]) -> str:
    base = "".join(c for c in nome if c not in "[]:*?/\\")[:28].strip() or "Protocolo"
    titulo, n = base, 2
    while titulo in usados:
        titulo = f"{base[:25]} ({n})"
        n += 1
    usados.add(titulo)
    return titulo


def _recebedor(itens: list[dict]) -> dict:
    """Dados do recebedor de um grupo consolidado (cliente com vários CNPJ,
    mesma raiz): a matriz (/0001) se estiver entre os CT-e, senão o CNPJ
    que mais aparece; o nome é o mais frequente (o mesmo cliente às vezes
    vem como "LTDA" e "LIMITADA")."""
    if not itens:
        return {}
    contagem = Counter(i["tomador_cnpj"] for i in itens if i["tomador_cnpj"])
    matriz = sorted(c for c in contagem if c[8:12] == "0001")
    cnpj = matriz[0] if matriz else (contagem.most_common(1)[0][0] if contagem else None)
    base = next((i for i in itens if i["tomador_cnpj"] == cnpj), itens[0])
    nome = Counter(i["tomador_nome"] for i in itens).most_common(1)[0][0]
    return {**base, "tomador_nome": nome}


def gerar_protocolo_faturas(db: Session, bips: list[Bipagem]) -> bytes:
    # Um grupo (aba) por filial emitente + cliente. Cliente com vários CNPJ
    # (filiais dele, mesma raiz -- ex: FL Brasil, Modular, Capivari) sai
    # consolidado numa aba só.
    grupos: dict[tuple, list[dict]] = {}
    cargas = cargas_dos_bips(db, bips)
    for bip in bips:
        item = _item_protocolo(cargas[bip.id], bip)
        if item:
            cliente = item["tomador_cnpj"][:8] if item["tomador_cnpj"] else item["tomador_nome"]
            grupos.setdefault((item["cnpj_filial"], cliente), []).append(item)

    capacidade = len(_SLOTS_PROTOCOLO)
    # Uma aba por grupo: (recebedor, páginas -- cada uma com até `capacidade`
    # CT-e). Grupo com mais CT-e continua em páginas novas na mesma aba.
    folhas = [
        (_recebedor(itens), [itens[i:i + capacidade] for i in range(0, len(itens), capacidade)])
        for itens in grupos.values()
    ] or [({}, [[]])]

    wb = openpyxl.load_workbook(MODELOS / "protocolo_envio.xlsx", rich_text=True)
    base = wb.active
    # Copia a aba modelo ainda vazia antes de preencher qualquer uma.
    abas = [base]
    for _ in folhas[1:]:
        nova = wb.copy_worksheet(base)
        _copiar_imagens(base, nova)
        nova.page_setup.orientation = base.page_setup.orientation
        nova.page_setup.paperSize = base.page_setup.paperSize
        nova.sheet_properties.pageSetUpPr = copy.copy(base.sheet_properties.pageSetUpPr)
        abas.append(nova)

    titulos: set[str] = set()
    for ws, (primeiro, paginas) in zip(abas, folhas):
        filial = dados_filial(primeiro.get("cnpj_filial"))
        razao = filial["razao_social"] or filial["apelido"]

        ws.title = _titulo_aba(primeiro.get("tomador_nome") or "Protocolo", titulos)
        _preparar_paginas(ws, len(paginas))  # copia a página ainda vazia
        for k, itens in enumerate(paginas):
            d = k * _LINHAS_PAGINA  # primeira linha da página k = 1 + d
            # Recebedor = tomador do serviço.
            ws.cell(row=5 + d, column=2, value=primeiro.get("tomador_nome"))
            ws.cell(row=6 + d, column=2, value=primeiro.get("tomador_endereco"))
            ws.cell(row=7 + d, column=2, value=fmt_cnpj(primeiro.get("tomador_cnpj")) or None)
            ws.cell(row=7 + d, column=5, value=primeiro.get("tomador_cidade"))
            # Emitente (faixa azul do topo): o modelo já vem com os dados da
            # matriz -- troca só o texto dentro da formatação (negrito
            # "CNPJ:"/"Endereço:"), sem perder o rich text da célula.
            _substituir(ws.cell(row=1 + d, column=3), _EMITENTE_MODELO["razao_social"], razao)
            _substituir(ws.cell(row=1 + d, column=5), _EMITENTE_MODELO["cnpj"], fmt_cnpj(filial["cnpj"]))
            _substituir(ws.cell(row=2 + d, column=3), _EMITENTE_MODELO["endereco"], filial["endereco"])

            for (linha, col_dacte, col_nf), item in zip(_SLOTS_PROTOCOLO, itens):
                for coluna, valor in ((col_dacte, item["dacte"]), (col_nf, item["nf"])):
                    celula = ws.cell(row=linha + d, column=coluna, value=valor)
                    celula.alignment = celula.alignment.copy(horizontal="center")

    return _salvar(wb)


# ----------------------------------- controle de faturamento (protocolos) ----
#
# Os comprovantes chegam todo dia e são bipados conforme chegam; o protocolo
# de faturas só deve levar os que ainda não foram faturados. Cada protocolo
# gerado marca os bips que entraram nele (`Bipagem.protocolo_id`), e o
# próximo protocolo do mesmo tomador só pega os pendentes.

SEM_TOMADOR = "sem-tomador"


def id_tomador(carga: Carga | None) -> str:
    """Mesmo `id` de `tomadores_disponiveis`: raiz do CNPJ ou "nome:<nome>"."""
    if carga is None:
        return SEM_TOMADOR
    if carga.cnpj_consignatario:
        return carga.cnpj_consignatario[:8]
    if (carga.consignatario or "").strip():
        return PREFIXO_TOMADOR_NOME + carga.consignatario.strip()
    return SEM_TOMADOR


def _pendentes_por_tomador(db: Session, empresas: set[str] | None = None) -> dict[str, dict]:
    grupos: dict[str, dict] = {}
    bips = (
        db.query(Bipagem)
        .filter(Bipagem.protocolo_id.is_(None))
        .order_by(Bipagem.bipado_em.asc())
        .all()
    )
    # Aqui só interessam tomador e visibilidade do CT-e: carga "leve" (sem ocorrência,
    # notas fiscais, endereços...), que era o grosso da transferência desta tela.
    cargas = cargas_dos_bips(db, bips, leve=True)
    for bip in bips:
        carga = cargas[bip.id]
        if not carga_visivel(carga, empresas):
            continue
        tid = id_tomador(carga)
        nome = (carga.consignatario if carga else None) or "TOMADOR NÃO IDENTIFICADO (fora da base)"
        g = grupos.setdefault(tid, {
            "id": tid,
            "nome": nome.strip(),
            "cnpj_raiz": carga.cnpj_consignatario[:8] if carga and carga.cnpj_consignatario else None,
            "quantidade": 0,
            "bips": [],
        })
        g["quantidade"] += 1
        g["bips"].append(bip)
    return grupos


def faturas_pendentes(db: Session, empresas: set[str] | None = None) -> list[dict]:
    """CT-e bipados que ainda não entraram em nenhum protocolo, por tomador
    (com `empresas`, só os CT-e dessas empresas)."""
    grupos = _pendentes_por_tomador(db, empresas)
    return sorted(
        ({k: v for k, v in g.items() if k != "bips"} for g in grupos.values()),
        key=lambda g: (g["nome"] or "").upper(),
    )


def protocolos_visiveis(db: Session, empresas: set[str], ids: list[int]) -> set[int]:
    """Entre os protocolos `ids`, os que têm pelo menos um CT-e das `empresas`.
    Lê só os bips desses protocolos e só os CT-e que eles citam (antes lia todos os
    CT-e da empresa e todos os bips já protocolados, a cada abertura da tela)."""
    ids = list(ids)
    if not ids:
        return set()
    bips = []
    for bloco in _em_blocos(ids):
        bips += db.query(Bipagem.protocolo_id, Bipagem.cnpj_filial, Bipagem.numero).filter(Bipagem.protocolo_id.in_(bloco)).all()
    por_filial: dict[str | None, set[str]] = {}
    for _, filial, numero in bips:
        if numero is not None:
            por_filial.setdefault(filial, set()).update(_candidatos_numero(numero))
    visiveis: set[tuple] = set()  # (filial, número do CT-e) das empresas
    for filial, candidatos in por_filial.items():
        for bloco in _em_blocos(sorted(candidatos)):
            for f, cte in db.query(Carga.cnpj_filial, Carga.cte).filter(
                Carga.cnpj_filial == filial, Carga.cte.in_(bloco), filtro_cargas(empresas)
            ):
                if cte and cte.isdigit():
                    visiveis.add((f, int(cte)))
    return {pid for pid, filial, numero in bips if (filial, numero) in visiveis}


def listar_protocolos(db: Session, empresas: set[str] | None, limite: int = 50) -> list[ProtocoloFatura]:
    """Os `limite` protocolos mais recentes (sem o arquivo) -- com `empresas`, só os que
    têm CT-e delas. Para o analista, olha os protocolos de 100 em 100 (do mais novo
    pro mais antigo) até juntar o suficiente, em vez de cruzar todos de uma vez."""
    base = db.query(ProtocoloFatura.id).order_by(ProtocoloFatura.criado_em.desc(), ProtocoloFatura.id.desc())
    if empresas is None:
        ids = [i for (i,) in base.limit(limite)]
    else:
        ids, inicio = [], 0
        while len(ids) < limite:
            pagina = [i for (i,) in base.offset(inicio).limit(100)]
            if not pagina:
                break
            ver = protocolos_visiveis(db, empresas, pagina)
            ids += [i for i in pagina if i in ver]
            inicio += 100
        ids = ids[:limite]
    if not ids:
        return []
    return (
        db.query(ProtocoloFatura)
        .options(defer(ProtocoloFatura.arquivo))
        .filter(ProtocoloFatura.id.in_(ids))
        .order_by(ProtocoloFatura.criado_em.desc(), ProtocoloFatura.id.desc())
        .all()
    )


def _e_cte_da_fatura(bip: Bipagem, numeros: set[int], filial: str | None) -> bool:
    """A fatura do GW lista CT-e ("CTE 096047/1"), nunca minuta -- e CT-e e
    minuta usam a mesma numeração na mesma filial."""
    return (
        bip.numero in numeros
        and (not filial or bip.cnpj_filial == filial)
        and serie_normalizada(bip.serie) != "M"
    )


def criar_protocolo_faturas(
    db: Session, tomador: str, empresas: set[str] | None = None, fatura: dict | None = None
) -> ProtocoloFatura | None:
    """Gera o protocolo com os CT-e pendentes do tomador e dá baixa neles.
    Com `empresas` (analista), só leva os CT-e dessas empresas. Com `fatura`
    (lida do PDF por `separar_faturas.ler_fatura_pdf`), só os CT-e dela -- os
    outros pendentes continuam pendentes. Retorna `None` se não houver
    pendentes."""
    grupo = _pendentes_por_tomador(db, empresas).get(tomador)
    if not grupo:
        return None
    bips_grupo = grupo["bips"]
    rotulo_fatura = None
    if fatura is not None:
        numeros = {int(n) for n in fatura["ctes"]}
        bips_grupo = [b for b in bips_grupo if _e_cte_da_fatura(b, numeros, fatura.get("cnpj_filial"))]
        if not bips_grupo:
            return None
        rotulo_fatura = f"{fatura['fatura']}/{fatura['ano']}"

    protocolo = ProtocoloFatura(tomador_id=tomador, tomador_nome=grupo["nome"], quantidade=0, fatura=rotulo_fatura)
    db.add(protocolo)
    db.flush()
    # Só marca os que continuam pendentes -- se outra pessoa gerou um
    # protocolo ao mesmo tempo, os que ela já pegou ficam de fora deste.
    ids = [b.id for b in bips_grupo]
    db.query(Bipagem).filter(Bipagem.id.in_(ids), Bipagem.protocolo_id.is_(None)).update(
        {Bipagem.protocolo_id: protocolo.id}, synchronize_session=False
    )
    bips = (
        db.query(Bipagem)
        .filter(Bipagem.protocolo_id == protocolo.id)
        .order_by(Bipagem.bipado_em.asc())
        .all()
    )
    if not bips:
        db.rollback()
        return None
    protocolo.quantidade = len(bips)
    protocolo.arquivo = gerar_protocolo_faturas(db, bips)
    db.commit()
    return protocolo


def resumo_fatura(db: Session, fatura: dict, protocolo_id: int | None) -> dict:
    """Como os CT-e da fatura ficaram: no protocolo gerado agora, já em outro
    protocolo (bipados e faturados antes) ou ainda não bipados."""
    numeros = {int(n) for n in fatura["ctes"]}
    filial = fatura.get("cnpj_filial")
    no_protocolo: set[int] = set()
    outros: dict[int, int] = {}  # número do CT-e -> protocolo em que já está
    bipados: set[int] = set()
    lista = sorted(numeros)
    for bloco in _em_blocos(lista):
        q = db.query(Bipagem).filter(Bipagem.numero.in_(bloco))
        if filial:
            q = q.filter(Bipagem.cnpj_filial == filial)
        for b in q:
            if not _e_cte_da_fatura(b, numeros, filial):
                continue
            bipados.add(b.numero)
            if protocolo_id is not None and b.protocolo_id == protocolo_id:
                no_protocolo.add(b.numero)
            elif b.protocolo_id is not None:
                outros.setdefault(b.numero, b.protocolo_id)
    pendentes_fora = bipados - no_protocolo - set(outros)
    nao_bipados = sorted(numeros - bipados)
    return {
        "total_fatura": len(numeros),
        "no_protocolo": len(no_protocolo),
        "em_outro_protocolo": len(outros),
        "outros_protocolos": sorted(set(outros.values())),
        # Bipados e pendentes, mas fora do escopo do analista ou de outro tomador.
        "pendentes_fora": len(pendentes_fora),
        "nao_bipados": len(nao_bipados),
        "nao_bipados_lista": [str(n).zfill(6) for n in nao_bipados],
    }


def desfazer_protocolo(db: Session, protocolo_id: int) -> bool:
    """Apaga o protocolo e devolve os CT-e dele pra lista de pendentes."""
    protocolo = db.query(ProtocoloFatura).filter(ProtocoloFatura.id == protocolo_id).first()
    if not protocolo:
        return False
    db.query(Bipagem).filter(Bipagem.protocolo_id == protocolo_id).update(
        {Bipagem.protocolo_id: None}, synchronize_session=False
    )
    db.delete(protocolo)
    db.commit()
    return True
