"""O que um analista pode ver: CT-e em que alguma das empresas dele (lista de
nomes em maiúsculas, cadastrada pelo supervisor) é tomador (consignatário) ou
remetente -- pelo nome ou pela RAIZ DO CNPJ: as raízes são as dos CT-e da base
que têm esses nomes, então o analista continua vendo a empresa quando o GW muda
a grafia do nome (ex: "BL EXRESS" -> "BL EXPRESS") e vê todas as filiais dela.
`empresas=None` em todas as funções = sem restrição (supervisor ou link de
acesso)."""

import logging
import time

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from .db import SessionLocal
from .models import Carga

logger = logging.getLogger("escopo")

# Raízes de CNPJ de cada lista de empresas -- recalculadas a cada 15 min (as
# listas mudam pouco e a consulta varre os CT-e da base).
_VALIDADE_RAIZES = 15 * 60
_cache_raizes: dict[frozenset, tuple[float, frozenset]] = {}


def nome_empresa(coluna):
    """Nome da empresa como é comparado com a lista do analista."""
    return func.upper(func.trim(coluna))


def raiz_cnpj(cnpj: str | None) -> str | None:
    """Os 8 primeiros dígitos de um CNPJ (14 dígitos) -- CPF não tem raiz."""
    return cnpj[:8] if cnpj and len(cnpj) == 14 and cnpj.isdigit() else None


def raizes_cnpj(empresas: set[str]) -> frozenset[str]:
    """Raízes de CNPJ das empresas: as dos CT-e da base em que um desses nomes
    é tomador ou remetente."""
    chave = frozenset(empresas)
    if not chave:
        return frozenset()
    agora = time.monotonic()
    guardado = _cache_raizes.get(chave)
    if guardado and agora - guardado[0] < _VALIDADE_RAIZES:
        return guardado[1]
    lista = list(chave)
    raizes: set[str] = set()
    db = SessionLocal()
    try:
        for coluna_nome, coluna_cnpj in (
            (Carga.consignatario, Carga.cnpj_consignatario),
            (Carga.remetente, Carga.cnpj_remetente),
        ):
            q = db.query(coluna_cnpj).filter(nome_empresa(coluna_nome).in_(lista), coluna_cnpj.isnot(None)).distinct()
            raizes.update(r for (cnpj,) in q if (r := raiz_cnpj(cnpj)))
    except Exception:
        # Sem as raízes, fica só a regra pelo nome (e não guarda, pra tentar de novo).
        logger.exception("Não foi possível ler as raízes de CNPJ das empresas do analista.")
        return frozenset()
    finally:
        db.close()
    resultado = frozenset(raizes)
    _cache_raizes[chave] = (agora, resultado)
    return resultado


def filtro_cargas(empresas: set[str]):
    """Condição SQL: CT-e de alguma das empresas (tomador ou remetente, pelo
    nome ou pela raiz do CNPJ)."""
    lista = list(empresas) or [""]
    raizes = list(raizes_cnpj(empresas)) or [""]
    return or_(
        nome_empresa(Carga.consignatario).in_(lista),
        nome_empresa(Carga.remetente).in_(lista),
        func.substr(Carga.cnpj_consignatario, 1, 8).in_(raizes),
        func.substr(Carga.cnpj_remetente, 1, 8).in_(raizes),
    )


def visivel_por_dados(consignatario, remetente, cnpj_consignatario, cnpj_remetente, empresas: set[str]) -> bool:
    """A mesma regra de `filtro_cargas`, pra um CT-e já em memória. Os CNPJ
    podem vir completos ou só a raiz."""
    nomes = {(consignatario or "").strip().upper(), (remetente or "").strip().upper()}
    if nomes & empresas:
        return True
    raizes = raizes_cnpj(empresas)
    return any((c or "")[:8] in raizes for c in (cnpj_consignatario, cnpj_remetente) if c and len(c) >= 8)


def carga_visivel(carga: Carga | None, empresas: set[str] | None) -> bool:
    if empresas is None:
        return True
    if carga is None:  # CT-e fora da base: não dá pra saber de quem é
        return False
    return visivel_por_dados(
        carga.consignatario, carga.remetente, carga.cnpj_consignatario, carga.cnpj_remetente, empresas
    )


def ctes_visiveis(db: Session, empresas: set[str]) -> set[tuple[str, int]]:
    """(CNPJ da filial, número) dos CT-e das empresas -- pra conferir bips
    (que guardam filial + número) sem consultar CT-e por CT-e."""
    linhas = db.query(Carga.cnpj_filial, Carga.cte).filter(filtro_cargas(empresas)).all()
    return {(filial, int(cte)) for filial, cte in linhas if cte and cte.isdigit()}
