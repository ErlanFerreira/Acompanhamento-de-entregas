import datetime
import hashlib
import io
import json
import logging
import re
import unicodedata
from urllib.parse import quote
from contextlib import asynccontextmanager
from copy import copy

import openpyxl
from openpyxl.styles import PatternFill
import requests
from fastapi import Depends, FastAPI, Form, Request, UploadFile
from starlette.concurrency import run_in_threadpool
from starlette.routing import Match
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, defer, undefer

from . import chave_cte, config, relatorios_bipagem, tipos_cte
from . import agendamento, bloqueio_login, escopo, gdc, historico, medidor_banco, planilha_marca
from . import painel_bips, painel_snapshot, separar_faturas
from .db import get_db
from .models import Bipagem, Carga, ConsultaItem, ConsultaJob, EmissaoCte, EmissaoRobo, Meta, ProtocoloFatura, TratativaComprovante, Usuario
from .security import (
    COOKIE_MAX_AGE,
    COOKIE_NAME,
    create_session_cookie,
    VIA_LINK,
    VIA_SENHA,
    VIA_USUARIO,
    conferir_senha,
    create_share_token,
    eh_supervisor,
    TELAS,
    TELAS_CHAVES,
    escopo_empresas,
    exigir_tela_api,
    exigir_tela_page,
    pode_ver_tela,
    telas_do_usuario,
    telas_salvas,
    url_inicial,
    hash_senha,
    is_authenticated,
    precisa_trocar_senha,
    require_acesso_completo_api,
    require_acesso_completo_page,
    require_auth_api,
    require_auth_page,
    require_emissao_api,
    require_emissao_page,
    require_supervisor_api,
    require_supervisor_page,
    tem_acesso_completo,
    pode_emitir_cte,
    pode_ver_sac,
    usuario_logado,
    verify_share_token,
)
from .seed import init_db_and_seed

logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # A sincronização periódica roda via GitHub Actions (ver .github/workflows/sync.yml),
    # não dentro do processo web -- necessário porque a Vercel roda o app como função
    # serverless (sem processo de fundo de longa duração).
    try:
        init_db_and_seed()
    except Exception:
        # Falha ao preparar o banco (ex.: coluna nova que não deu pra criar) não
        # pode tirar o site inteiro do ar -- só as telas que usam o que faltou.
        logging.getLogger("startup").exception("Falha ao preparar o banco na inicialização (seguindo mesmo assim).")
    yield


app = FastAPI(lifespan=lifespan)
app.include_router(historico.router)
app.include_router(gdc.router)
app.include_router(agendamento.router)
app.include_router(planilha_marca.router)
app.include_router(painel_bips.router)


@app.exception_handler(SQLAlchemyError)
async def erro_de_banco(request: Request, exc: SQLAlchemyError):
    """Banco fora do ar ou com problema: responde com a causa (só a mensagem
    do driver, sem o SQL) em vez de um "Internal Server Error" sem explicação."""
    logging.getLogger("banco").exception("Erro de banco em %s", request.url.path)
    if request.url.path.startswith("/api/"):
        detalhe = " ".join(str(getattr(exc, "orig", exc)).split())[:300]
        return JSONResponse({"erro": f"Banco de dados indisponível ou com problema: {detalhe}"}, status_code=503)
    return HTMLResponse("<h1>Banco de dados indisponível</h1><p>Tente de novo em alguns minutos.</p>", status_code=503)


@app.middleware("http")
async def medir_uso_do_banco(request: Request, call_next):
    """Atribui o que as consultas devolvem à rota que as fez (ver
    app/medidor_banco.py e a tela /uso-banco)."""
    origem = request.url.path
    for rota in app.router.routes:
        if rota.matches(request.scope)[0] == Match.FULL:
            origem = getattr(rota, "name", None) or origem
            break
    token = medidor_banco.iniciar_requisicao(origem)
    try:
        return await call_next(request)
    finally:
        if medidor_banco.terminar_requisicao(token):
            await run_in_threadpool(medidor_banco.gravar)


app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")
# Usados no menu (base.html): esconder as telas restritas de quem entrou pelo
# link de acesso, mostrar Usuários só pro supervisor e o nome do analista.
templates.env.globals["tem_acesso_completo"] = tem_acesso_completo
templates.env.globals["eh_supervisor"] = eh_supervisor
templates.env.globals["usuario_logado"] = usuario_logado
templates.env.globals["pode_ver_sac"] = pode_ver_sac
templates.env.globals["pode_emitir_cte"] = pode_emitir_cte
templates.env.globals["pode_ver_tela"] = pode_ver_tela


@app.exception_handler(HTTPException)
async def redirect_aware_exception_handler(request: Request, exc: HTTPException):
    location = (exc.headers or {}).get("Location")
    if exc.status_code == 303 and location:
        return RedirectResponse(url=location, status_code=303)
    return await http_exception_handler(request, exc)


# ---------------------------------------------------------------- auth ----

@app.get("/", response_class=HTMLResponse)
def root(request: Request):
    return RedirectResponse(url="/painel" if is_authenticated(request) else "/login")


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if is_authenticated(request):
        return RedirectResponse(url="/painel")
    return templates.TemplateResponse("login.html", {"request": request, "error": None})


@app.post("/login", response_class=HTMLResponse)
def login_submit(request: Request, senha: str = Form(...), usuario: str = Form(""), db: Session = Depends(get_db)):
    """Sem usuário: senha geral (supervisor). Com usuário: login do analista.
    Várias senhas erradas bloqueiam o login por um tempo (ver bloqueio_login)."""
    login = usuario.strip().lower()[:40]
    chaves = bloqueio_login.chaves_tentativa(request, login)

    def recusar(erro: str, status: int = 401):
        return templates.TemplateResponse("login.html", {"request": request, "error": erro, "usuario": usuario}, status_code=status)

    minutos = bloqueio_login.minutos_bloqueado(db, chaves)
    if minutos:
        dica = " ou peça ao supervisor para desbloquear" if login else ""
        return recusar(f"Muitas tentativas com senha errada. Acesso bloqueado por {minutos} minuto(s) -- "
                       f"tente de novo depois{dica}.", 429)
    if login:
        u = db.query(Usuario).filter(Usuario.login == login).first()
        if not u or not u.ativo or not conferir_senha(senha, u.senha_hash):
            bloqueio_login.registrar_falha(db, chaves)
            return recusar("Usuário ou senha incorretos.")
        token = create_session_cookie(VIA_USUARIO, u.id)
    else:
        if not config.PAINEL_SENHA or senha != config.PAINEL_SENHA:
            bloqueio_login.registrar_falha(db, chaves)
            return recusar("Senha incorreta.")
        token = create_session_cookie(VIA_SENHA)
    bloqueio_login.limpar(db, chaves[:1])  # zera o contador do login/senha usado (o do endereço vence sozinho)
    resp = RedirectResponse(url="/painel", status_code=303)
    resp.set_cookie(COOKIE_NAME, token, max_age=COOKIE_MAX_AGE, httponly=True, samesite="lax")
    return resp


def _form_troca(request: Request, erro: str | None = None, status: int = 200):
    return templates.TemplateResponse(
        "trocar_senha.html",
        {"request": request, "erro": erro, "obrigatoria": precisa_trocar_senha(request), "analista": usuario_logado(request)},
        status_code=status,
    )


@app.get("/trocar-senha", response_class=HTMLResponse)
def trocar_senha_page(request: Request):
    """Troca de senha do analista -- obrigatória no primeiro acesso (e depois
    que o supervisor redefine a senha); fora isso, opcional pelo menu."""
    if not usuario_logado(request):
        return RedirectResponse(url="/painel" if is_authenticated(request) else "/login", status_code=303)
    return _form_troca(request)


@app.post("/trocar-senha", response_class=HTMLResponse)
def trocar_senha_submit(
    request: Request,
    nova: str = Form(...),
    confirmar: str = Form(...),
    atual: str = Form(""),
    db: Session = Depends(get_db),
):
    analista = usuario_logado(request)
    if not analista:
        return RedirectResponse(url="/login", status_code=303)
    u = db.get(Usuario, analista["id"])
    # Na troca obrigatória a pessoa acabou de entrar com a senha provisória;
    # na opcional, confirma a atual (sessão aberta num computador alheio).
    if not precisa_trocar_senha(request):
        chaves = bloqueio_login.chaves_tentativa(request, u.login)
        if bloqueio_login.minutos_bloqueado(db, chaves):
            return _form_troca(request, "Muitas tentativas com senha errada. Tente de novo mais tarde.", 429)
        if not conferir_senha(atual, u.senha_hash):
            bloqueio_login.registrar_falha(db, chaves)
            return _form_troca(request, "Senha atual incorreta.", 400)
    if len(nova) < SENHA_MIN:
        return _form_troca(request, f"A nova senha deve ter pelo menos {SENHA_MIN} caracteres.", 400)
    if nova != confirmar:
        return _form_troca(request, "A confirmação não confere com a nova senha.", 400)
    if conferir_senha(nova, u.senha_hash):
        return _form_troca(request, "A nova senha deve ser diferente da atual.", 400)
    u.senha_hash = hash_senha(nova)
    u.trocar_senha = False
    db.commit()
    return RedirectResponse(url="/painel", status_code=303)


@app.get("/logout")
def logout():
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(COOKIE_NAME)
    return resp


@app.get("/acesso/{token}")
def acesso_via_link(token: str):
    """Login automático via link compartilhável (sem digitar senha) -- ver
    botão "Copiar link de acesso" no painel."""
    if not verify_share_token(token):
        return RedirectResponse(url="/login")
    session_token = create_session_cookie(VIA_LINK)
    resp = RedirectResponse(url="/painel", status_code=303)
    resp.set_cookie(COOKIE_NAME, session_token, max_age=COOKIE_MAX_AGE, httponly=True, samesite="lax")
    return resp


@app.get("/api/link-acesso", dependencies=[Depends(require_auth_api)])
def api_link_acesso(request: Request):
    # O link abre o painel sem filtro de empresa -- analista não gera.
    if usuario_logado(request):
        return JSONResponse({"erro": "Not Found"}, status_code=404)
    token = create_share_token()
    url = str(request.base_url).rstrip("/") + f"/acesso/{token}"
    return {"url": url}


# ------------------------------------------------------------- painel -----

@app.get("/sem-acesso", response_class=HTMLResponse, dependencies=[Depends(require_auth_page)])
def sem_acesso_page(request: Request):
    """Analista sem nenhuma tela liberada -- o supervisor marca as telas na tela Usuários."""
    destino = url_inicial(request)
    if destino != "/sem-acesso":
        return RedirectResponse(url=destino)
    return templates.TemplateResponse("sem_acesso.html", {"request": request, "active": ""})


@app.get("/painel", response_class=HTMLResponse, dependencies=[Depends(exigir_tela_page("painel"))])
def painel_page(request: Request):
    return templates.TemplateResponse("painel.html", {"request": request, "active": "painel"})


@app.get("/historico", response_class=HTMLResponse, dependencies=[Depends(exigir_tela_page("historico"))])
def historico_page(request: Request):
    """Tendência dos números dia a dia (foto gravada a cada sincronização)."""
    return templates.TemplateResponse("historico.html", {"request": request, "active": "historico"})


@app.get("/gdc", response_class=HTMLResponse, dependencies=[Depends(exigir_tela_page("gdc"))])
def gdc_page(request: Request):
    return templates.TemplateResponse("gdc.html", {"request": request, "active": "gdc", "banco_proprio": gdc.BANCO_PROPRIO})


@app.get("/agendamento", response_class=HTMLResponse, dependencies=[Depends(exigir_tela_page("agendamento"))])
def agendamento_page(request: Request):
    return templates.TemplateResponse("agendamento.html", {"request": request, "active": "agendamento"})


@app.get("/comprovantes", response_class=HTMLResponse, dependencies=[Depends(exigir_tela_page("comprovantes"))])
def comprovantes_page(request: Request):
    """Quantos CT-e têm comprovante de entrega no GW (coluna "Data
    Comprovante" do relatório) e quantos ainda faltam -- usa os mesmos dados
    de /api/cargas, a conta é feita no navegador (static/comprovantes.js).
    Só pra quem entrou com a senha (não aparece pra quem veio pelo link de
    acesso)."""
    return templates.TemplateResponse("comprovantes.html", {"request": request, "active": "comprovantes"})


# Conversão de um CT-e no formato do Painel: fica em painel_snapshot.py porque a
# sincronização monta o mesmo formato (Painel pronto) sem passar pelo ORM.
_row_to_dict = painel_snapshot.registro_para_dict


# Escopo do analista (ver app/escopo.py): CT-e em que alguma das empresas
# dele é tomador ou remetente.
_nome_empresa = escopo.nome_empresa
_filtro_empresas = escopo.filtro_cargas


def _carga_no_escopo(request: Request, carga: Carga | None) -> bool:
    return carga is not None and escopo.carga_visivel(carga, escopo_empresas(request))


# Resposta de /api/cargas já montada, guardada em memória enquanto não entra
# sincronização nova (os CT-e só mudam nela): quem abre o painel várias vezes
# não faz o banco reenviar tudo a cada vez. A chave inclui o escopo (empresas
# do analista), então um analista nunca recebe o que é de outro.
_CACHE_CARGAS: dict = {}
_CACHE_CARGAS_MAX = 8


def _cargas_cacheadas(chave, validade: str, gerar) -> bytes:
    dado = _CACHE_CARGAS.get(chave)
    if dado and dado[0] == validade:
        return dado[1]
    corpo = gerar()
    if len(_CACHE_CARGAS) >= _CACHE_CARGAS_MAX:
        _CACHE_CARGAS.pop(next(iter(_CACHE_CARGAS)))
    _CACHE_CARGAS[chave] = (validade, corpo)
    return corpo


@app.get("/api/cargas", dependencies=[Depends(exigir_tela_api("painel", "comprovantes"))])
def api_cargas(
    request: Request,
    data_inicial: str | None = None,
    data_final: str | None = None,
    busca: str | None = None,
    db: Session = Depends(get_db),
):
    """CT-e do escopo de quem pediu. As telas pedem só o período que estão
    mostrando (`data_inicial`): carregar os ~40 mil CT-e a cada abertura gastou
    a transferência de rede mensal do plano gratuito do banco. `busca` procura
    em todas as datas (CT-e, NF, tomador, destinatário), no máximo 300."""
    empresas = escopo_empresas(request)
    last_sync_at = db.query(Meta).filter(Meta.chave == "last_sync_at").first()
    validade = last_sync_at.valor if last_sync_at and last_sync_at.valor else ""
    busca = (busca or "").strip().lower()[:60] or None
    hoje = datetime.date.today().isoformat()

    # ETag: o navegador que já tem esta versão (mesmo escopo, período e
    # sincronização) recebe 304 sem o banco reler os CT-e -- recarregar a página
    # ou voltar a um período já visto não gasta transferência da Neon.
    etag = None
    if not busca and validade:
        escopo_txt = sorted(empresas) if empresas is not None else None
        etag = '"' + hashlib.sha1(repr((escopo_txt, data_inicial, data_final, hoje, validade)).encode()).hexdigest()[:32] + '"'
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "private, no-cache"})

    def gerar() -> bytes:
        total_q = db.query(func.count(Carga.id))
        filtro = _filtro_empresas(empresas) if empresas is not None else None
        if filtro is not None:
            total_q = total_q.filter(filtro)

        # Painel pronto (app/painel_snapshot.py): o arquivo compactado do período,
        # montado na sincronização -- ~1/8 do que sairia lendo as linhas de cargas.
        pronto = None if busca else painel_snapshot.ler(db, validade, data_inicial, data_final, empresas)
        if pronto is not None:
            records, bytes_do_banco = pronto
            rotulo = "cargas_pronto"
        else:
            # Sem as colunas que a resposta não usa: menos bytes saindo do banco. Só adie o que
            # registro_para_dict NÃO lê -- coluna adiada e lida vira uma consulta por CT-e.
            q = db.query(Carga).options(
                defer(Carga.cte_redespacho), defer(Carga.endereco_consignatario), defer(Carga.atualizado_em),
            )
            if filtro is not None:
                q = q.filter(filtro)
            if data_inicial:
                q = q.filter(Carga.emissao >= data_inicial)
            if data_final:
                q = q.filter(Carga.emissao <= data_final)
            if busca:
                like = f"%{busca}%"
                q = q.filter(or_(
                    func.lower(Carga.cte).like(like), func.lower(func.coalesce(Carga.notas_fiscais, "")).like(like),
                    func.lower(func.coalesce(Carga.consignatario, "")).like(like),
                    func.lower(func.coalesce(Carga.destinatario, "")).like(like),
                )).limit(300)
            records = [_row_to_dict(r) for r in q.all()]
            bytes_do_banco = None  # estimado pelo tamanho da resposta, abaixo
            rotulo = "cargas_busca" if busca else "cargas_banco"
        meta = {
            "gerado_em": validade[:10] if validade else hoje,
            # Instante exato da última sincronização (UTC) -- a tela mostra "há X h".
            "sincronizado_em": (validade[:23] + "Z") if validade else None,
            "referencia": hoje,
            "total": total_q.scalar() or 0,  # todos os CT-e do escopo, não só os carregados
            "carregados": len(records),
            "carregado_desde": data_inicial or None,  # None = todas as datas
            "fonte": "Webtrans (GW Sistemas) - relatório \"Pendências\", atualização automática",
        }
        corpo = json.dumps({"meta": meta, "records": records}, ensure_ascii=False).encode("utf-8")
        # Quanto desta leitura saiu do banco (meta 'uso:AAAA-MM-DD:<rotulo>' = chamadas|bytes).
        painel_snapshot.contar_uso(db, rotulo, bytes_do_banco if bytes_do_banco is not None else len(corpo))
        return corpo

    if busca:
        corpo = gerar()
    else:
        corpo = _cargas_cacheadas((frozenset(empresas) if empresas is not None else None, data_inicial, data_final, hoje), validade, gerar)
    cabecalhos = {"ETag": etag, "Cache-Control": "private, no-cache"} if etag else {}
    return Response(content=corpo, media_type="application/json", headers=cabecalhos)


# ------------------------------------------- tratativas de comprovante ----

SITUACOES_TRATATIVA = ("andamento", "resolvido")


def _tratativa_to_dict(t: TratativaComprovante) -> dict:
    return {
        "id": t.id,
        "id_cte": t.id_cte,
        "cte": t.cte,
        "serie": t.serie,
        "notas_fiscais": t.notas_fiscais,
        "cliente": t.cliente,
        "situacao": t.situacao,
        "texto": t.texto,
        "responsavel": t.responsavel,
        "criado_em": t.criado_em.isoformat() + "Z" if t.criado_em else None,
    }


def _tratativas_do_analista(db: Session, empresas: set[str], tratativas: list[TratativaComprovante]) -> list[TratativaComprovante]:
    """Só as tratativas de CT-e das empresas do analista -- pelo CT-e
    sincronizado ou, se ele já saiu da janela, pelo cliente gravado no
    lançamento. As tratativas podem estar em outro banco que os CT-e (ver
    app/db.py), então a conferência é feita aqui e não num JOIN/subconsulta."""
    ids = {t.id_cte for t in tratativas}
    visiveis: set[str] = set()
    if ids:
        try:
            visiveis = {i for (i,) in db.query(Carga.id_cte).filter(Carga.id_cte.in_(ids), _filtro_empresas(empresas))}
        except SQLAlchemyError:
            db.rollback()  # banco principal fora do ar: sobra o filtro pelo cliente
    return [t for t in tratativas if t.id_cte in visiveis or (t.cliente or "").strip().upper() in empresas]


@app.get("/api/tratativas", dependencies=[Depends(exigir_tela_api("comprovantes"))])
def api_tratativas(request: Request, db: Session = Depends(get_db)):
    """As tratativas lançadas (são poucas, digitadas à mão) -- a tela agrupa
    por CT-e e busca por CT-e/NF no navegador."""
    rows = db.query(TratativaComprovante).order_by(TratativaComprovante.criado_em.asc()).all()
    empresas = escopo_empresas(request)
    if empresas is not None:
        rows = _tratativas_do_analista(db, empresas, rows)
    return {"tratativas": [_tratativa_to_dict(t) for t in rows]}


@app.post("/api/tratativas", dependencies=[Depends(exigir_tela_api("comprovantes"))])
def api_tratativas_registrar(request: Request, payload: dict, db: Session = Depends(get_db)):
    id_cte = str(payload.get("id_cte") or "").strip()
    texto = str(payload.get("texto") or "").strip()
    situacao = str(payload.get("situacao") or "").strip()
    responsavel = str(payload.get("responsavel") or "").strip()[:120] or None
    if not texto:
        return JSONResponse({"erro": "Descreva o que está sendo feito."}, status_code=400)
    if situacao not in SITUACOES_TRATATIVA:
        return JSONResponse({"erro": "Situação inválida."}, status_code=400)
    carga = db.query(Carga).filter(Carga.id_cte == id_cte).first()
    if not _carga_no_escopo(request, carga):
        return JSONResponse({"erro": "CT-e não encontrado."}, status_code=404)
    analista = usuario_logado(request)
    if analista:
        responsavel = analista["nome"]  # lançamento do analista sai sempre no nome dele
    t = TratativaComprovante(
        id_cte=carga.id_cte,
        cte=carga.cte,
        serie=carga.serie,
        notas_fiscais=carga.notas_fiscais,
        cliente=carga.consignatario,
        situacao=situacao,
        texto=texto[:5000],
        responsavel=responsavel,
    )
    db.add(t)
    db.commit()
    return _tratativa_to_dict(t)


@app.delete("/api/tratativas/{tratativa_id}", dependencies=[Depends(exigir_tela_api("comprovantes"))])
def api_tratativas_remover(request: Request, tratativa_id: int, db: Session = Depends(get_db)):
    """Apaga um lançamento feito por engano."""
    t = db.get(TratativaComprovante, tratativa_id)
    empresas = escopo_empresas(request)
    if not t or (empresas is not None and not _tratativas_do_analista(db, empresas, [t])):
        return JSONResponse({"erro": "Tratativa não encontrada."}, status_code=404)
    db.delete(t)
    db.commit()
    return {"ok": True}


# ------------------------------------------------ usuários (analistas) ----

LOGIN_RE = re.compile(r"^[a-z0-9._-]{3,40}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")
SENHA_MIN = 6


@app.get("/usuarios", response_class=HTMLResponse, dependencies=[Depends(require_supervisor_page)])
def usuarios_page(request: Request):
    return templates.TemplateResponse("usuarios.html", {"request": request, "active": "usuarios"})


_BANCOS_USO = {
    "p": "Principal (cargas)", "n": "Painel pronto", "h": "Histórico", "c": "Comprovantes (bips e tratativas)",
    "t": "Protocolos de fatura", "u": "Usuários (login)", "a": "Agendamento", "e": "Emissão de CT-e",
    "s": "Consultas de notas (e reserva dos bancos sem projeto próprio)", "b": "Bips e protocolos (antigo)", "o": "Outro",
}
_COTA_MB_DIA = 5 * 1024 / 30  # plano gratuito da Neon: 5 GB/mês de transferência por projeto


@app.get("/uso-banco", response_class=HTMLResponse, dependencies=[Depends(require_supervisor_page)])
def uso_banco_page(request: Request, dias: int = 7, db: Session = Depends(get_db)):
    """Quanto cada tela/robô tirou de cada banco (medido em app/medidor_banco.py)."""
    medidor_banco.gravar()  # o que esta instância ainda tinha na memória
    dias = max(1, min(dias, 60))
    hoje = datetime.date.today()
    desde = (hoje - datetime.timedelta(days=dias - 1)).isoformat()
    # Medições com mais de 60 dias não servem pra nada.
    db.query(Meta).filter(Meta.chave.like("ub:%"), Meta.chave < f"ub:{(hoje - datetime.timedelta(days=60)).isoformat()}").delete(
        synchronize_session=False)
    db.commit()

    por_dia: dict[tuple[str, str], int] = {}
    origens: dict[tuple[str, str], list[int]] = {}
    for m in db.query(Meta).filter(Meta.chave.like("ub:%"), Meta.chave >= f"ub:{desde}"):
        try:
            _, dia, banco, origem = m.chave.split(":", 3)
            consultas, linhas, nbytes = (int(x) for x in m.valor.split("|"))
        except ValueError:
            continue
        por_dia[(dia, banco)] = por_dia.get((dia, banco), 0) + nbytes
        soma = origens.setdefault((banco, origem), [0, 0, 0])
        soma[0] += consultas
        soma[1] += linhas
        soma[2] += nbytes

    total_banco = {}
    for (banco, _), (_, _, nbytes) in origens.items():
        total_banco[banco] = total_banco.get(banco, 0) + nbytes
    linhas_tabela = [
        {
            "banco": _BANCOS_USO.get(banco, banco), "origem": origem, "consultas": c, "linhas": l,
            "mb": b / 1048576, "mb_dia": b / 1048576 / dias,
            "pct": 100 * b / total_banco[banco] if total_banco.get(banco) else 0,
        }
        for (banco, origem), (c, l, b) in sorted(origens.items(), key=lambda x: -x[1][2])
    ]
    dias_lista = sorted({d for d, _ in por_dia}, reverse=True)
    bancos = [b for b in _BANCOS_USO if any(k[1] == b for k in por_dia)]
    tabela_dias = [
        {"dia": d, "mb": {b: por_dia.get((d, b), 0) / 1048576 for b in bancos}} for d in dias_lista
    ]
    return templates.TemplateResponse("uso_banco.html", {
        "request": request, "active": "uso_banco", "dias": dias, "linhas": linhas_tabela,
        "tabela_dias": tabela_dias, "bancos": [(b, _BANCOS_USO[b]) for b in bancos], "cota_dia": _COTA_MB_DIA,
        "erro_gravacao": medidor_banco.ultimo_erro,
    })


def _usuario_to_dict(u: Usuario, bloqueado_ate: datetime.datetime | None = None) -> dict:
    return {
        "id": u.id,
        "nome": u.nome,
        "login": u.login,
        "ativo": u.ativo,
        "email": u.email or "",
        "acesso_sac": bool(u.acesso_sac),
        "emite_cte": bool(u.emite_cte),
        "telas": [c for c in TELAS_CHAVES if c in telas_do_usuario(
            {"telas": telas_salvas(u.telas), "emite_cte": u.emite_cte, "acesso_sac": u.acesso_sac})],
        "trocar_senha": bool(u.trocar_senha),
        "empresas": json.loads(u.empresas or "[]"),
        "criado_em": u.criado_em.isoformat() + "Z" if u.criado_em else None,
        "bloqueado_ate": bloqueado_ate.isoformat() + "Z" if bloqueado_ate else None,
    }


@app.get("/api/usuarios", dependencies=[Depends(require_supervisor_api)])
def api_usuarios(db: Session = Depends(get_db)):
    rows = db.query(Usuario).options(undefer(Usuario.telas)).order_by(func.lower(Usuario.nome)).all()
    bloqueios = bloqueio_login.bloqueios_de_usuarios(db)
    return {"usuarios": [_usuario_to_dict(u, bloqueios.get(u.login)) for u in rows],
            "telas": [{"chave": c, "nome": n, "padrao": p} for c, n, _, p in TELAS]}


@app.post("/api/usuarios/{usuario_id}/desbloquear", dependencies=[Depends(require_supervisor_api)])
def api_usuarios_desbloquear(usuario_id: int, db: Session = Depends(get_db)):
    """Libera um analista bloqueado por senhas erradas antes do tempo."""
    u = db.get(Usuario, usuario_id)
    if not u:
        return JSONResponse({"erro": "Analista não encontrado."}, status_code=404)
    bloqueio_login.limpar(db, [f"usuario:{u.login}"])
    return _usuario_to_dict(u)


@app.get("/api/empresas", dependencies=[Depends(require_supervisor_api)])
def api_empresas(db: Session = Depends(get_db)):
    """Empresas que aparecem nos CT-e como tomador ou remetente, com quantos
    CT-e em cada papel -- é a lista que o supervisor marca pra cada analista."""
    empresas: dict[str, dict] = {}
    for papel, coluna in (("tomador", Carga.consignatario), ("remetente", Carga.remetente)):
        nome = _nome_empresa(coluna)
        for valor, total in db.query(nome, func.count()).group_by(nome).all():
            if not valor:
                continue
            e = empresas.setdefault(valor, {"nome": valor, "tomador": 0, "remetente": 0})
            e[papel] += total
    return {"empresas": sorted(empresas.values(), key=lambda e: e["nome"])}


def _validar_usuario(db: Session, payload: dict, usuario_id: int | None) -> tuple[dict | None, str | None]:
    nome = " ".join(str(payload.get("nome") or "").split())[:120]
    login = str(payload.get("login") or "").strip().lower()
    senha = str(payload.get("senha") or "")
    empresas = sorted({" ".join(str(e).split()).upper() for e in (payload.get("empresas") or []) if str(e).strip()})
    email = str(payload.get("email") or "").strip().lower()
    if email and (len(email) > 255 or not EMAIL_RE.match(email)):
        return None, "E-mail inválido. Use o formato nome@empresa.com.br (ou deixe em branco)."
    if not nome:
        return None, "Informe o nome do analista."
    if not LOGIN_RE.match(login):
        return None, "O login deve ter de 3 a 40 caracteres: letras minúsculas, números, ponto, hífen ou sublinhado."
    if usuario_id is None and not senha:
        return None, "Defina uma senha."
    if senha and len(senha) < SENHA_MIN:
        return None, f"A senha deve ter pelo menos {SENHA_MIN} caracteres."
    existente = db.query(Usuario).filter(Usuario.login == login).first()
    if existente and existente.id != usuario_id:
        return None, "Já existe um analista com esse login."
    telas = None  # None = o formulário não mexeu nas telas
    acesso_sac, emite_cte = bool(payload.get("acesso_sac")), bool(payload.get("emite_cte"))
    if "telas" in payload:
        pedidas = payload.get("telas")
        telas = [c for c in TELAS_CHAVES if isinstance(pedidas, list) and c in pedidas]
        acesso_sac, emite_cte = "sac" in telas, "emissao" in telas  # os dois avisos antigos acompanham
    return {"nome": nome, "login": login, "senha": senha, "empresas": empresas, "email": email or None,
            "acesso_sac": acesso_sac, "emite_cte": emite_cte, "telas": telas}, None


@app.post("/api/usuarios", dependencies=[Depends(require_supervisor_api)])
def api_usuarios_criar(payload: dict, db: Session = Depends(get_db)):
    dados, erro = _validar_usuario(db, payload, None)
    if erro:
        return JSONResponse({"erro": erro}, status_code=400)
    u = Usuario(
        nome=dados["nome"], login=dados["login"], senha_hash=hash_senha(dados["senha"]),
        empresas=json.dumps(dados["empresas"], ensure_ascii=False), ativo=True, trocar_senha=True,
        email=dados["email"], acesso_sac=dados["acesso_sac"], emite_cte=dados["emite_cte"],
        telas=json.dumps(dados["telas"]) if dados["telas"] is not None else None,
    )
    db.add(u)
    db.commit()
    return _usuario_to_dict(u)


@app.put("/api/usuarios/{usuario_id}", dependencies=[Depends(require_supervisor_api)])
def api_usuarios_editar(usuario_id: int, payload: dict, db: Session = Depends(get_db)):
    """Edita nome, login, empresas e situação; a senha só muda se vier
    preenchida. Desativar derruba o acesso do analista na hora."""
    u = db.get(Usuario, usuario_id)
    if not u:
        return JSONResponse({"erro": "Analista não encontrado."}, status_code=404)
    dados, erro = _validar_usuario(db, payload, usuario_id)
    if erro:
        return JSONResponse({"erro": erro}, status_code=400)
    u.nome, u.login = dados["nome"], dados["login"]
    u.empresas = json.dumps(dados["empresas"], ensure_ascii=False)
    if "email" in payload:  # quem não manda o campo (ex.: Desativar) não apaga o e-mail
        u.email = dados["email"]
    if "telas" in payload:
        u.telas = json.dumps(dados["telas"])
        u.acesso_sac, u.emite_cte = dados["acesso_sac"], dados["emite_cte"]
    else:
        if "acesso_sac" in payload:
            u.acesso_sac = dados["acesso_sac"]
        if "emite_cte" in payload:
            u.emite_cte = dados["emite_cte"]
    if dados["senha"]:
        # Senha nova definida pelo supervisor é provisória: o analista troca
        # no próximo acesso.
        u.senha_hash = hash_senha(dados["senha"])
        u.trocar_senha = True
        bloqueio_login.limpar(db, [f"usuario:{u.login}"])  # senha nova também desbloqueia
    if "ativo" in payload:
        u.ativo = bool(payload["ativo"])
    db.commit()
    return _usuario_to_dict(u)


def _dispatch_workflow(workflow_file: str, inputs: dict | None = None):
    """Dispara um workflow do GitHub Actions (workflow_dispatch).

    O app web (Vercel) não roda a automação de navegador diretamente -- ela
    precisa de um Chromium instalado, inviável numa função serverless. Isso
    só enfileira o job no GitHub; quem processa é o runner do Actions.
    """
    if not config.GITHUB_REPO or not config.GITHUB_DISPATCH_TOKEN:
        return {"ok": False, "erro": "GITHUB_REPO/GITHUB_DISPATCH_TOKEN não configurados nesta implantação."}
    url = f"https://api.github.com/repos/{config.GITHUB_REPO}/actions/workflows/{workflow_file}/dispatches"
    headers = {
        "Authorization": f"Bearer {config.GITHUB_DISPATCH_TOKEN}",
        "Accept": "application/vnd.github+json",
    }
    body = {"ref": "main"}
    if inputs:
        body["inputs"] = inputs
    try:
        resp = requests.post(url, headers=headers, json=body, timeout=15)
        if resp.status_code >= 300:
            return {"ok": False, "erro": f"GitHub respondeu {resp.status_code}: {resp.text[:300]}"}
        return {"ok": True}
    except requests.RequestException as exc:
        return {"ok": False, "erro": str(exc)}


@app.post("/api/sync/run", dependencies=[Depends(require_auth_api)])
def api_sync_run():
    """Dispara a sincronização periódica fora do horário agendado.

    Assíncrono -- o resultado aparece no painel após o workflow terminar
    (~1-2 min), não instantaneamente.
    """
    resultado = _dispatch_workflow("sync.yml")
    if not resultado["ok"]:
        return JSONResponse(resultado, status_code=502 if "GitHub respondeu" in resultado.get("erro", "") else 500)
    return {"ok": True, "queued": True}


# ------------------------------------------------------- emissão CT-e -----
#
# O bot (app/emissao_cte.py) roda em etapas -- ver o docstring de EmissaoCte
# -- no robô instalado no PC do escritório (scripts/robo_emissao.py) quando
# ele está ligado, ou no GitHub Actions. A tela só cria o pedido, mostra o
# que o bot achou e repassa as decisões (qual CT-e, valor do frete, salvar).

# Robô do PC sem sinal de vida há mais que isso = desligado (ele avisa a
# cada 30 s).
_SEGUNDOS_ROBO_LIGADO = 90
# Lote: até quantas chaves por envio.
_MAX_LOTE = 200

# Pedido "preparando"/"salvando" parado há mais que isso = o workflow morreu
# sem avisar (ou o GitHub não alocou máquina). Folga para a fila: as
# emissões rodam uma por vez (concurrency do emissao_cte.yml).
_MINUTOS_MAX_EMISSAO = 30


def _robo_ligado(db: Session) -> EmissaoRobo | None:
    limite = datetime.datetime.utcnow() - datetime.timedelta(seconds=_SEGUNDOS_ROBO_LIGADO)
    return (
        db.query(EmissaoRobo)
        .filter(EmissaoRobo.visto_em >= limite)
        .order_by(EmissaoRobo.visto_em.desc())
        .first()
    )


def _expirar_emissoes_paradas(db: Session) -> None:
    limite = datetime.datetime.utcnow() - datetime.timedelta(minutes=_MINUTOS_MAX_EMISSAO)
    q = db.query(EmissaoCte).filter(EmissaoCte.status.in_(("preparando", "salvando")), EmissaoCte.atualizado_em < limite)
    if _robo_ligado(db):
        # Na fila do robô do PC (ainda não pego): num lote grande pode esperar
        # bastante a vez -- não é travamento.
        q = q.filter(or_(EmissaoCte.executor.is_(None), EmissaoCte.executor != "local"))
    paradas = q.all()
    for em in paradas:
        if em.status == "salvando":
            em.erro_mensagem = (
                f"O salvamento não respondeu em {_MINUTOS_MAX_EMISSAO} minutos. CONFIRA na tela de "
                "Conhecimentos do GW se o CT-e foi gravado antes de pedir de novo."
            )
        else:
            em.erro_mensagem = f"O bot não respondeu em {_MINUTOS_MAX_EMISSAO} minutos. Faça um novo pedido."
        em.status = "erro"
    if paradas:
        db.commit()


def _emissao_to_dict(em: EmissaoCte) -> dict:
    return {
        "id": em.id,
        "criado_em": em.criado_em.isoformat() + "Z" if em.criado_em else None,
        "solicitante": em.solicitante,
        "tipo": em.tipo,
        "tipo_rotulo": tipos_cte.TIPOS.get(em.tipo, ("", em.tipo))[1],
        "chave_nfe": em.chave_nfe,
        "status": em.status,
        "opcoes": json.loads(em.opcoes) if em.opcoes else [],
        "resumo": json.loads(em.resumo) if em.resumo else None,
        "frete_calculado": em.frete_calculado,
        "frete_final": em.frete_final,
        "total_prestacao": em.total_prestacao,
        "numero_ct": em.numero_ct,
        "mensagens": json.loads(em.mensagens) if em.mensagens else [],
        "erro_mensagem": em.erro_mensagem,
        "executor": em.executor,
        "lote": em.lote,
        "salvar_direto": bool(em.salvar_direto),
        "cubagem": em.cubagem,
        "atualizado_em": em.atualizado_em.isoformat() + "Z" if em.atualizado_em else None,
    }


def _disparar_emissao(db: Session, em: EmissaoCte, acao: str):
    """Manda a etapa pro robô do PC (se estiver ligado, ele pega em segundos)
    ou dispara no GitHub Actions; se não conseguir, o pedido vira "erro" na
    hora (senão ficaria esperando um bot que nunca vai rodar)."""
    if _robo_ligado(db):
        em.executor = "local"
        db.commit()
        return _emissao_to_dict(em)
    em.executor = "github"
    db.commit()
    resultado = _dispatch_workflow("emissao_cte.yml", {"emissao_id": str(em.id), "acao": acao})
    if not resultado["ok"]:
        em.status = "erro"
        em.erro_mensagem = f"Não consegui acionar o bot: {resultado['erro']}"[:990]
        db.commit()
        return JSONResponse({"erro": em.erro_mensagem}, status_code=502)
    return _emissao_to_dict(em)


@app.get("/emissao", response_class=HTMLResponse, dependencies=[Depends(require_emissao_page)])
def emissao_page(request: Request):
    analista = usuario_logado(request)
    tipos = [
        {"valor": k, "rotulo": v[1], "icone": tipos_cte.EXPLICACOES[k][0], "explicacao": tipos_cte.EXPLICACOES[k][1],
         "da_nota": k in tipos_cte.TIPOS_DA_NOTA, "oculto": k in tipos_cte.TIPOS_OCULTOS}
        for k, v in tipos_cte.TIPOS.items()
    ]
    return templates.TemplateResponse("emissao.html", {
        "request": request, "active": "emissao", "tipos": tipos,
        # Analista: o pedido sai no nome dele (a tela não pergunta).
        "solicitante_fixo": analista["nome"] if analista else "",
    })


@app.get("/api/emissoes", dependencies=[Depends(require_emissao_api)])
def api_emissoes_list(request: Request, lote: str = "", desde: str = "", db: Session = Depends(get_db)):
    """`desde` (só com `lote`): o `atualizado_em` mais novo que a tela já recebeu -- volta
    só o que mudou depois disso. A tela acompanha o lote de 5 em 5 segundos; reler os até
    200 pedidos completos a cada vez gastava a transferência de rede mensal do banco."""
    _expirar_emissoes_paradas(db)
    q = db.query(EmissaoCte)
    analista = usuario_logado(request)
    if analista:  # o analista vê os pedidos dele; o supervisor, todos
        q = q.filter(EmissaoCte.solicitante == analista["nome"])
    if lote:
        q = q.filter(EmissaoCte.lote == lote)
        if desde:
            try:
                q = q.filter(EmissaoCte.atualizado_em > datetime.datetime.fromisoformat(desde.rstrip("Z")))
            except ValueError:
                pass  # data inválida: volta o lote inteiro
        rows = q.order_by(EmissaoCte.id).limit(_MAX_LOTE).all()
    else:
        rows = q.order_by(EmissaoCte.criado_em.desc()).limit(30).all()
    return {"emissoes": [_emissao_to_dict(em) for em in rows]}


@app.get("/api/emissoes/robo", dependencies=[Depends(require_emissao_api)])
def api_emissoes_robo(db: Session = Depends(get_db)):
    """Se o robô do PC está ligado (pedidos saem em segundos) e quantos
    pedidos estão na fila dele."""
    robo = _robo_ligado(db)
    fila = (
        db.query(func.count(EmissaoCte.id))
        .filter(EmissaoCte.status.in_(("preparando", "salvando")), EmissaoCte.executor.like("local%"))
        .scalar()
    ) if robo else 0
    return {
        "ligado": bool(robo),
        "nome": robo.nome if robo else None,
        "situacao": robo.situacao if robo else None,
        "fila": fila,
    }


@app.post("/api/emissoes/lote", dependencies=[Depends(require_emissao_api)])
def api_emissoes_lote(request: Request, payload: dict, db: Session = Depends(get_db)):
    """Várias chaves de uma vez, mesmo tipo. Cada chave vira um pedido (o
    robô vai emitindo em sequência); com "salvar direto", os que baterem
    (frete calculado pelo GW, um CT-e original só) já saem salvos, e só as
    exceções esperam alguém. Chave inválida, repetida no lote, com pedido em
    andamento ou já salva com esse tipo fica de fora (volta na resposta)."""
    tipo = str(payload.get("tipo") or "").strip()
    solicitante = str(payload.get("solicitante") or "").strip()[:120]
    analista = usuario_logado(request)
    if analista:
        solicitante = analista["nome"]
    if tipo not in tipos_cte.TIPOS:
        return JSONResponse({"erro": "Escolha o tipo de CT-e."}, status_code=400)
    if not solicitante:
        return JSONResponse({"erro": "Informe quem está pedindo a emissão."}, status_code=400)
    linhas = [str(c).strip() for c in (payload.get("chaves") or []) if str(c).strip()]
    if not linhas:
        return JSONResponse({"erro": "Informe ao menos uma chave."}, status_code=400)
    if len(linhas) > _MAX_LOTE:
        return JSONResponse({"erro": f"No máximo {_MAX_LOTE} chaves por lote."}, status_code=400)

    _expirar_emissoes_paradas(db)
    lote = datetime.datetime.utcnow().strftime("%y%m%d%H%M%S%f")[:16]
    criados, recusadas, vistas = [], [], set()
    for linha in linhas:
        # "chave" ou "chave;m³" (cubagem, pro frete por peso/cubagem).
        partes = re.split(r"[;\t ]+", linha, maxsplit=1)
        linha, cubagem = partes[0], None
        if len(partes) > 1 and partes[1].strip():
            try:
                cubagem = float(partes[1].strip().replace(",", "."))
            except ValueError:
                recusadas.append({"chave": linha, "motivo": f"Cubagem inválida ({partes[1].strip()})"})
                continue
        try:
            chave = tipos_cte.validar_chave_nfe(linha)
        except tipos_cte.EmissaoError as e:
            recusadas.append({"chave": linha, "motivo": str(e).rstrip(".")})
            continue
        if chave in vistas:
            recusadas.append({"chave": chave, "motivo": "Repetida neste lote."})
            continue
        vistas.add(chave)
        anteriores = db.query(EmissaoCte).filter(EmissaoCte.chave_nfe == chave, EmissaoCte.tipo == tipo)
        if anteriores.filter(EmissaoCte.status.in_(_STATUS_EM_ANDAMENTO)).first():
            recusadas.append({"chave": chave, "motivo": "Já tem pedido em andamento."})
            continue
        salvo = anteriores.filter(EmissaoCte.status == "salvo").first()
        if salvo:
            recusadas.append({"chave": chave, "motivo": f"Já tem CT-e salvo com esse tipo ({salvo.numero_ct})."})
            continue
        em = EmissaoCte(tipo=tipo, chave_nfe=chave, solicitante=solicitante, status="preparando",
                        lote=lote, salvar_direto=bool(payload.get("salvar_direto")),
                        cubagem=cubagem if cubagem and cubagem > 0 else None)
        db.add(em)
        criados.append(em)
    db.commit()
    for em in criados:
        resposta = _disparar_emissao(db, em, "preparar")
        if isinstance(resposta, JSONResponse):  # GitHub fora: os outros também não iriam
            break
    return {"lote": lote, "criados": len(criados), "recusadas": recusadas, "robo_ligado": bool(_robo_ligado(db))}


@app.get("/api/emissoes/{emissao_id}", dependencies=[Depends(require_emissao_api)])
def api_emissoes_status(emissao_id: int, db: Session = Depends(get_db)):
    _expirar_emissoes_paradas(db)
    em = db.query(EmissaoCte).filter(EmissaoCte.id == emissao_id).first()
    if not em:
        return JSONResponse({"erro": "Pedido não encontrado."}, status_code=404)
    return _emissao_to_dict(em)


_STATUS_EM_ANDAMENTO = ("preparando", "escolher", "conferir", "salvando")


@app.post("/api/emissoes", dependencies=[Depends(require_emissao_api)])
def api_emissoes_criar(request: Request, payload: dict, db: Session = Depends(get_db)):
    tipo = str(payload.get("tipo") or "").strip()
    solicitante = str(payload.get("solicitante") or "").strip()[:120]
    analista = usuario_logado(request)
    if analista:
        solicitante = analista["nome"]  # pedido do analista sai sempre no nome dele
    if tipo not in tipos_cte.TIPOS:
        return JSONResponse({"erro": "Escolha o tipo de CT-e."}, status_code=400)
    if not solicitante:
        return JSONResponse({"erro": "Informe quem está pedindo a emissão."}, status_code=400)
    try:
        chave = tipos_cte.validar_chave_nfe(str(payload.get("chave") or ""))
    except tipos_cte.EmissaoError as e:
        return JSONResponse({"erro": str(e)}, status_code=400)

    # Mesma NF e mesmo tipo: um pedido em andamento é retomado (não abre
    # outro), e um CT-e já salvo só é emitido de novo se a pessoa confirmar
    # -- evita CT-e em dobro quando duas pessoas atendem o mesmo caso.
    _expirar_emissoes_paradas(db)
    anteriores = db.query(EmissaoCte).filter(EmissaoCte.chave_nfe == chave, EmissaoCte.tipo == tipo)
    andamento = anteriores.filter(EmissaoCte.status.in_(_STATUS_EM_ANDAMENTO)).first()
    if andamento:
        return JSONResponse({"em_andamento": _emissao_to_dict(andamento)}, status_code=409)
    salvo = anteriores.filter(EmissaoCte.status == "salvo").order_by(EmissaoCte.criado_em.desc()).first()
    if salvo and not payload.get("confirmar_repetido"):
        return JSONResponse({"ja_salvo": _emissao_to_dict(salvo)}, status_code=409)

    em = EmissaoCte(tipo=tipo, chave_nfe=chave, solicitante=solicitante, status="preparando")
    db.add(em)
    db.commit()
    return _disparar_emissao(db, em, "preparar")


def _mudar_status(db: Session, emissao_id: int, de: tuple[str, ...], valores: dict) -> EmissaoCte | None:
    """Troca o status só se ainda estiver num dos esperados -- num UPDATE
    só, pra dois cliques (ou duas pessoas) não dispararem a mesma etapa
    duas vezes (ex: salvar o mesmo CT-e em dobro)."""
    alterados = (
        db.query(EmissaoCte)
        .filter(EmissaoCte.id == emissao_id, EmissaoCte.status.in_(de))
        .update({**valores, "atualizado_em": datetime.datetime.utcnow()}, synchronize_session=False)
    )
    db.commit()
    return db.query(EmissaoCte).filter(EmissaoCte.id == emissao_id).first() if alterados else None


@app.post("/api/emissoes/{emissao_id}/escolher", dependencies=[Depends(require_emissao_api)])
def api_emissoes_escolher(emissao_id: int, payload: dict, db: Session = Depends(get_db)):
    cte_id = str(payload.get("cte_id") or "").strip()
    em = db.query(EmissaoCte).filter(EmissaoCte.id == emissao_id).first()
    if not em:
        return JSONResponse({"erro": "Pedido não encontrado."}, status_code=404)
    if cte_id not in {str(o.get("id")) for o in json.loads(em.opcoes or "[]")}:
        return JSONResponse({"erro": "Escolha um dos CT-e da lista."}, status_code=400)
    em = _mudar_status(db, emissao_id, ("escolher",), {"status": "preparando", "cte_original_id": cte_id})
    if not em:
        return JSONResponse({"erro": "Esse pedido não está mais aguardando escolha."}, status_code=409)
    return _disparar_emissao(db, em, "preparar")


@app.post("/api/emissoes/{emissao_id}/salvar", dependencies=[Depends(require_emissao_api)])
def api_emissoes_salvar(emissao_id: int, payload: dict, db: Session = Depends(get_db)):
    try:
        frete = round(float(str(payload.get("frete") or "").replace(",", ".")), 2)
    except ValueError:
        frete = 0
    if frete <= 0:
        return JSONResponse({"erro": "Informe o valor do frete."}, status_code=400)
    em = _mudar_status(db, emissao_id, ("conferir",), {"status": "salvando", "frete_final": frete})
    if not em:
        return JSONResponse({"erro": "Esse pedido não está mais aguardando conferência."}, status_code=409)
    return _disparar_emissao(db, em, "salvar")


@app.post("/api/emissoes/{emissao_id}/cubagem", dependencies=[Depends(require_emissao_api)])
def api_emissoes_cubagem(emissao_id: int, payload: dict, db: Session = Depends(get_db)):
    """Frete por peso/cubagem e a nota sem os m³: com a cubagem informada, o
    bot prepara de novo e o GW calcula o frete pela tabela."""
    try:
        m3 = round(float(str(payload.get("cubagem") or "").replace(",", ".")), 4)
    except ValueError:
        m3 = 0
    if m3 <= 0:
        return JSONResponse({"erro": "Informe a cubagem em m³ (ex.: 1,25)."}, status_code=400)
    em = _mudar_status(db, emissao_id, ("conferir",),
                       {"status": "preparando", "cubagem": m3, "frete_calculado": None, "total_prestacao": None})
    if not em:
        return JSONResponse({"erro": "Esse pedido não está mais aguardando conferência."}, status_code=409)
    return _disparar_emissao(db, em, "preparar")


@app.post("/api/emissoes/{emissao_id}/cancelar", dependencies=[Depends(require_emissao_api)])
def api_emissoes_cancelar(emissao_id: int, db: Session = Depends(get_db)):
    em = _mudar_status(db, emissao_id, ("escolher", "conferir", "erro"), {"status": "cancelado"})
    if not em:
        return JSONResponse({"erro": "Esse pedido não pode mais ser cancelado."}, status_code=409)
    return _emissao_to_dict(em)


# ------------------------------------------------------------ bipagem -----

@app.get("/bipagem", response_class=HTMLResponse, dependencies=[Depends(exigir_tela_page("bipagem"))])
def bipagem_page(request: Request):
    return templates.TemplateResponse("bipagem.html", {"request": request, "active": "bipagem"})


# ------------------------------------------------------ separar CT-e / fatura --
# Bipa o conhecimento (o nosso ou o DACTE do parceiro) e a tela diz em qual
# fatura carregada ele entrou. As faturas abertas e os CT-e já bipados ficam no
# banco até alguém finalizar a fatura (outra pessoa continua de onde parou).

_MAX_PDF_FATURA = 15 * 1024 * 1024


def _quem_separa(request: Request) -> str:
    u = usuario_logado(request)
    return (u.get("nome") or u.get("login") or "Analista") if u else "Supervisor"


@app.get("/separar-faturas", response_class=HTMLResponse, dependencies=[Depends(exigir_tela_page("separar_faturas"))])
def separar_faturas_page(request: Request):
    return templates.TemplateResponse("separar_faturas.html", {"request": request, "active": "separar_faturas"})


@app.get("/api/separar-faturas/abertas", dependencies=[Depends(exigir_tela_api("separar_faturas"))])
def api_separar_faturas_abertas(db: Session = Depends(get_db), ctes: int = 1):
    """Faturas abertas e os CT-e já bipados (ctes=0: sem a lista de CT-e de cada uma)."""
    return {"faturas": separar_faturas.listar_abertas(db, com_ctes=bool(ctes))}


@app.post("/api/separar-faturas/fatura", dependencies=[Depends(exigir_tela_api("separar_faturas"))])
async def api_separar_faturas_ler_pdf(request: Request, arquivo: UploadFile, db: Session = Depends(get_db)):
    """Lê o PDF da fatura do GW e deixa a fatura aberta para separação."""
    conteudo = await arquivo.read()
    if not conteudo or len(conteudo) > _MAX_PDF_FATURA:
        return JSONResponse({"erro": "Arquivo vazio ou grande demais."}, status_code=400)
    try:
        fatura = await run_in_threadpool(separar_faturas.ler_fatura_pdf, conteudo)
    except separar_faturas.FaturaIlegivel as exc:
        return JSONResponse({"erro": f"{arquivo.filename}: {exc}"}, status_code=400)
    fatura["arquivo"] = arquivo.filename
    fatura["id"] = await run_in_threadpool(separar_faturas.abrir_fatura, db, fatura, _quem_separa(request))
    return fatura


@app.post("/api/separar-faturas/importar", dependencies=[Depends(exigir_tela_api("separar_faturas"))])
def api_separar_faturas_importar(request: Request, payload: dict, db: Session = Depends(get_db)):
    """Contagem que estava salva só no navegador (versão anterior da tela) -> banco."""
    if not str(payload.get("fatura") or "").isdigit() or not isinstance(payload.get("ctes"), list):
        return JSONResponse({"erro": "Fatura inválida."}, status_code=400)
    quem = _quem_separa(request)
    fid = separar_faturas.abrir_fatura(db, payload, quem)
    separar_faturas.marcar(db, [{"fatura_id": fid, "cte": c} for c in (payload.get("separados") or [])][:5000], quem,
                           empresas=escopo_empresas(request))
    return {"id": fid}


@app.post("/api/separar-faturas/marcar", dependencies=[Depends(exigir_tela_api("separar_faturas"))])
def api_separar_faturas_marcar(request: Request, payload: dict, db: Session = Depends(get_db)):
    """Marca CT-e como separados (bip que achou a fatura) -- e grava o bip da
    Emissão de Protocolo de cada um, pra não precisar bipar de novo lá."""
    marcas = [m for m in (payload.get("marcas") or []) if isinstance(m, dict)][:200]
    leitura = str(payload.get("leitura") or "")[:200] or None
    return {"marcas": separar_faturas.marcar(db, marcas, _quem_separa(request), leitura, escopo_empresas(request))}


@app.post("/api/separar-faturas/sincronizar-bipagem", dependencies=[Depends(exigir_tela_api("separar_faturas"))])
def api_separar_faturas_sincronizar_bipagem(request: Request, db: Session = Depends(get_db)):
    """CT-e separados antes de a separação gravar o bip da Emissão de Protocolo:
    grava agora (com a data em que foram separados)."""
    return {"gravados": separar_faturas.sincronizar_bips(db, escopo_empresas(request))}


@app.post("/api/separar-faturas/finalizar", dependencies=[Depends(exigir_tela_api("separar_faturas"))])
def api_separar_faturas_finalizar(request: Request, payload: dict, db: Session = Depends(get_db)):
    try:
        fid = int(payload.get("fatura_id"))
    except (TypeError, ValueError):
        return JSONResponse({"erro": "Fatura inválida."}, status_code=400)
    return {"ok": separar_faturas.finalizar(db, fid, _quem_separa(request))}


@app.post("/api/separar-faturas/consultar", dependencies=[Depends(exigir_tela_api("separar_faturas"))])
def api_separar_faturas_consultar(request: Request, payload: dict, db: Session = Depends(get_db)):
    """CT-e nossos que o documento bipado representa -- só consulta, não registra bip."""
    raizes = {str(r)[:8] for r in (payload.get("clientes") or []) if str(r or "").isdigit()}
    filiais = {str(f) for f in (payload.get("filiais") or []) if str(f or "").isdigit()}
    return separar_faturas.consultar(db, str(payload.get("leitura") or ""), raizes, filiais, escopo_empresas(request))


@app.post("/api/separar-faturas/detalhes", dependencies=[Depends(exigir_tela_api("separar_faturas"))])
def api_separar_faturas_detalhes(request: Request, payload: dict, db: Session = Depends(get_db)):
    """CT-e do parceiro, NF e destino dos CT-e de uma fatura (lista dos que faltam)."""
    filial = str(payload.get("cnpj_filial") or "")
    ctes = [str(n) for n in (payload.get("ctes") or []) if str(n or "").isdigit()][:5000]
    return {"detalhes": separar_faturas.detalhes_fatura(db, filial if filial.isdigit() else None, ctes,
                                                        escopo_empresas(request))}


def _resultado_bipagem(db: Session, leitura: str, empresas: set[str] | None = None) -> dict:
    # Aceita a chave do nosso CT-e/minuta, a do DACTE do parceiro
    # (redespacho), a da DANFE ou o número da NF digitado -- em todos os
    # casos `dados` sai com o NOSSO documento.
    try:
        dados, carga = relatorios_bipagem.resolver_leitura(db, leitura)
    except chave_cte.ChaveInvalida as exc:
        return {"ok": False, "leitura": leitura, "erro": str(exc)}
    if dados.get("nf_nao_encontrada"):
        return {"ok": False, "leitura": leitura, "erro": (
            f"NF {dados['nf_bipada']} não está em nenhum CT-e da base sincronizada"
            + (" desse emitente." if dados.get("modelo") == chave_cte.MODELO_NFE else ".")
        )}
    if dados.get("nf_ambigua"):
        lista = "; ".join(
            f"CT-e {c['cte']}{'/' + c['serie'] if c['serie'] else ''} ({(c['remetente'] or '')[:30]})"
            for c in dados["nf_ambigua"]
        )
        return {"ok": False, "leitura": leitura, "erro": (
            f"NF {dados['nf_bipada']} está em mais de um CT-e: {lista}. "
            + ("Bipe o DACTE." if dados.get("modelo") == chave_cte.MODELO_NFE else "Bipe a DANFE ou o DACTE.")
        )}
    if not escopo.carga_visivel(carga, empresas):
        # Analista só bipa CT-e das empresas dele -- CT-e ainda fora da base
        # também fica de fora (não dá pra saber de quem é).
        if not carga:
            erro = "CT-e ainda não está na base sincronizada -- não dá pra confirmar se é de uma das suas empresas."
        else:
            # Diz de quem é o CT-e, pra quem bipa (ou o supervisor) achar a
            # causa: empresa faltando no cadastro do analista, nome diferente
            # no GW, ou a empresa dele só como destinatário.
            def nome(v):
                return (v or "").strip() or "—"
            erro = (
                f"CT-e {carga.cte} não é de nenhuma das suas empresas -- "
                f"tomador: {nome(carga.consignatario)}; remetente: {nome(carga.remetente)}."
            )
            if (carga.destinatario or "").strip().upper() in empresas:
                erro += (
                    f" A sua empresa {nome(carga.destinatario)} é só o destinatário dele"
                    " (a Emissão de Protocolo libera pelo tomador ou pelo remetente)."
                )
        return {"ok": False, "leitura": leitura, "erro": erro}
    resultado = {"ok": True, **dados, "encontrado": carga is not None}
    if not carga:
        # Emitente que não é filial nossa = provavelmente o DACTE de um
        # parceiro cujo número não aparece como redespacho em CT-e nosso.
        raiz = dados["cnpj_emitente"][:8]
        resultado["emitente_externo"] = not db.query(
            db.query(Carga.id).filter(Carga.cnpj_filial.like(f"{raiz}%")).exists()
        ).scalar()
    if carga:
        resultado.update({
            "cte": carga.cte,
            "notas_fiscais": carga.notas_fiscais,
            "cte_redespacho": carga.cte_redespacho,
            "emissao": carga.emissao,
            "remetente": carga.remetente,
            "consignatario": carga.consignatario,
            "cnpj_consignatario": carga.cnpj_consignatario,
            "destinatario": carga.destinatario,
            "cidade_dest": carga.cidade_dest,
            "uf_dest": carga.uf_dest,
            "status": carga.status,
            "estado": carga.estado,
        })
    return resultado


def _bip_do_mesmo_documento(db: Session, resultado: dict) -> Bipagem | None:
    """Bip já feito do mesmo CT-e/minuta nosso por outra chave (ex: bipou o
    DACTE do parceiro e depois o nosso, do mesmo transporte)."""
    serie = relatorios_bipagem.serie_normalizada(resultado["serie"])
    for b in (
        db.query(Bipagem)
        .filter(Bipagem.cnpj_filial == resultado["cnpj_emitente"], Bipagem.numero == resultado["numero"])
        .order_by(Bipagem.bipado_em.asc())
    ):
        serie_bip = relatorios_bipagem.serie_normalizada(b.serie)
        if serie is None or serie_bip is None or serie_bip == serie:
            return b
    return None


@app.post("/api/bipagem", dependencies=[Depends(exigir_tela_api("bipagem"))])
def api_bipagem_registrar(request: Request, payload: dict, db: Session = Depends(get_db)):
    """Registra um bip -- o mesmo bip vale pro controle de comprovantes e
    pro protocolo de faturas. Repetir a mesma chave não cria outro registro:
    volta `duplicado` com a data do primeiro bip."""
    resultado = _resultado_bipagem(db, str(payload.get("leitura") or ""), escopo_empresas(request))
    if not resultado["ok"]:
        return resultado

    bip = (
        db.query(Bipagem)
        .filter(Bipagem.chave == resultado["chave"])
        .order_by(Bipagem.bipado_em.asc())
        .first()
    ) or _bip_do_mesmo_documento(db, resultado)
    resultado["duplicado"] = bip is not None
    if bip:
        # Pode ter sido bipado antes pela outra chave (a nossa ou a do
        # parceiro) -- a tela identifica o bip pela chave gravada.
        resultado["chave"] = bip.chave
    if not bip:
        bip = Bipagem(
            chave=resultado["chave"],
            finalidade=relatorios_bipagem.FINALIDADE_GERAL,
            cnpj_filial=resultado["cnpj_emitente"],
            numero=resultado["numero"],
            serie=resultado["serie"],
        )
        db.add(bip)
        db.commit()
    resultado["bipado_em"] = bip.bipado_em.isoformat() + "Z"
    resultado["protocolo_id"] = bip.protocolo_id
    return resultado


@app.delete("/api/bipagem", dependencies=[Depends(exigir_tela_api("bipagem"))])
def api_bipagem_remover(request: Request, chave: str, db: Session = Depends(get_db)):
    """Desfaz um bip (ex: bipado por engano) -- no controle de comprovantes
    o CT-e volta a ficar sem data de envio. Não desfaz bip que já entrou num
    protocolo de faturas (desfaça o protocolo antes)."""
    empresas = escopo_empresas(request)
    if empresas is not None:
        bip_existente = db.query(Bipagem).filter(Bipagem.chave == chave).first()
        carga = relatorios_bipagem.carga_do_bip(db, bip_existente) if bip_existente else None
        if not escopo.carga_visivel(carga, empresas):
            return JSONResponse({"erro": "CT-e não encontrado."}, status_code=404)
    faturado = (
        db.query(Bipagem.protocolo_id)
        .filter(Bipagem.chave == chave, Bipagem.protocolo_id.isnot(None))
        .first()
    )
    if faturado:
        return JSONResponse(
            {"erro": f"Esse CT-e já está no protocolo de faturas nº {faturado[0]} -- desfaça o protocolo antes."},
            status_code=409,
        )
    db.query(Bipagem).filter(Bipagem.chave == chave).delete()
    db.commit()
    return {"ok": True}


def _xlsx_response(conteudo: bytes, nome: str) -> StreamingResponse:
    return StreamingResponse(
        io.BytesIO(conteudo),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{nome}"'},
    )


@app.get("/api/bipagem/tomadores", dependencies=[Depends(exigir_tela_api("bipagem"))])
def api_bipagem_tomadores(request: Request, db: Session = Depends(get_db)):
    return {"tomadores": relatorios_bipagem.tomadores_disponiveis(db, escopo_empresas(request))}


@app.get("/api/bipagem/controle", dependencies=[Depends(exigir_tela_api("bipagem"))])
def api_bipagem_controle(request: Request, tomador: str, mes: str, responsavel: str = "", db: Session = Depends(get_db)):
    """Controle mensal de comprovantes (modelo "SETEMBRO - GUANABARA") --
    `tomador` é a raiz (8 dígitos) do CNPJ ou "nome:<nome>" (ver
    `tomadores_disponiveis`), `mes` no formato AAAA-MM."""
    m = re.fullmatch(r"(\d{4})-(\d{2})", mes or "")
    prefixo = relatorios_bipagem.PREFIXO_TOMADOR_NOME
    if tomador.startswith(prefixo) and tomador[len(prefixo):].strip():
        tomador_id, sufixo = tomador, "".join(c for c in tomador[len(prefixo):] if c.isalnum())[:30]
    else:
        tomador_id = sufixo = "".join(c for c in tomador if c.isdigit())[:8]
        if len(tomador_id) != 8:
            tomador_id = None
    if not m or not 1 <= int(m.group(2)) <= 12 or not tomador_id:
        return JSONResponse({"erro": "Informe o tomador e o mês (AAAA-MM)."}, status_code=400)
    ano, mes_num = int(m.group(1)), int(m.group(2))
    empresas = escopo_empresas(request)
    if empresas is not None and tomador_id not in {t["id"] for t in relatorios_bipagem.tomadores_disponiveis(db, empresas)}:
        return JSONResponse({"erro": "Tomador fora das suas empresas."}, status_code=404)
    conteudo = relatorios_bipagem.gerar_controle_comprovantes(db, tomador_id, ano, mes_num, responsavel.strip(), empresas)
    return _xlsx_response(conteudo, f"controle_comprovantes_{sufixo}_{mes}.xlsx")


def _protocolo_to_dict(p: ProtocoloFatura) -> dict:
    return {
        "id": p.id,
        # "Z": gravado em UTC -- sem isso o navegador mostra 3h adiantado.
        "criado_em": p.criado_em.isoformat() + "Z" if p.criado_em else None,
        "tomador_id": p.tomador_id,
        "tomador_nome": p.tomador_nome,
        "quantidade": p.quantidade,
        "fatura": p.fatura,
    }


@app.get("/api/bipagem/faturas/pendentes", dependencies=[Depends(exigir_tela_api("bipagem"))])
def api_faturas_pendentes(request: Request, db: Session = Depends(get_db)):
    """CT-e bipados que ainda não entraram em nenhum protocolo de faturas."""
    return {"pendentes": relatorios_bipagem.faturas_pendentes(db, escopo_empresas(request))}


@app.post("/api/bipagem/faturas/protocolos", dependencies=[Depends(exigir_tela_api("bipagem"))])
def api_faturas_gerar_protocolo(request: Request, payload: dict, db: Session = Depends(get_db)):
    """Gera o protocolo de envio de faturas (modelo "ENVIO DE COMPROVANTE -
    PETROCARGAS") com os CT-e pendentes do tomador e dá baixa neles -- o
    próximo protocolo não leva de novo os mesmos comprovantes. O arquivo
    fica guardado; baixe por `/api/bipagem/faturas/protocolos/{id}/arquivo`."""
    tomador = str(payload.get("tomador") or "")
    protocolo = relatorios_bipagem.criar_protocolo_faturas(db, tomador, escopo_empresas(request))
    if not protocolo:
        return JSONResponse({"erro": "Nenhum CT-e pendente de protocolo para esse tomador."}, status_code=404)
    chaves = [b.chave for b in db.query(Bipagem).filter(Bipagem.protocolo_id == protocolo.id)]
    return {**_protocolo_to_dict(protocolo), "chaves": chaves}


@app.post("/api/bipagem/faturas/protocolos/por-fatura", dependencies=[Depends(exigir_tela_api("bipagem"))])
async def api_faturas_protocolo_por_fatura(
    request: Request, arquivo: UploadFile, tomador: str = Form(...), db: Session = Depends(get_db)
):
    """Gera o protocolo só com os CT-e pendentes do tomador que estão na
    fatura (PDF do GW, o mesmo da tela "Separar por fatura") -- pra dividir
    os comprovantes bipados de um cliente conforme as faturas dele. Os
    pendentes que não estão na fatura continuam pendentes."""
    conteudo = await arquivo.read()
    if not conteudo or len(conteudo) > _MAX_PDF_FATURA:
        return JSONResponse({"erro": f"{arquivo.filename}: arquivo vazio ou grande demais."}, status_code=400)
    try:
        fatura = await run_in_threadpool(separar_faturas.ler_fatura_pdf, conteudo)
    except separar_faturas.FaturaIlegivel as exc:
        return JSONResponse({"erro": f"{arquivo.filename}: {exc}"}, status_code=400)
    rotulo = f"{fatura['fatura']}/{fatura['ano']}"

    # Fatura de outro cliente: o sacado tem outra raiz de CNPJ.
    raiz_tomador = tomador if tomador.isdigit() and len(tomador) == 8 else None
    raiz_fatura = (fatura.get("cnpj_cliente") or "")[:8] or None
    if raiz_tomador and raiz_fatura and raiz_fatura != raiz_tomador:
        return JSONResponse({"erro": (
            f"A fatura {rotulo} é de outro cliente (CNPJ {relatorios_bipagem.fmt_cnpj(fatura['cnpj_cliente'])})."
        )}, status_code=400)

    empresas = escopo_empresas(request)
    protocolo = await run_in_threadpool(relatorios_bipagem.criar_protocolo_faturas, db, tomador, empresas, fatura)
    resumo = await run_in_threadpool(relatorios_bipagem.resumo_fatura, db, fatura, protocolo.id if protocolo else None)
    if not protocolo:
        return JSONResponse({
            "erro": f"Nenhum CT-e da fatura {rotulo} está pendente de protocolo para esse tomador.",
            "fatura": rotulo, "resumo": resumo,
        }, status_code=404)
    chaves = [b.chave for b in db.query(Bipagem).filter(Bipagem.protocolo_id == protocolo.id)]
    return {**_protocolo_to_dict(protocolo), "chaves": chaves, "resumo": resumo}


def _protocolo_permitido(request: Request, db: Session, protocolo_id: int) -> bool:
    empresas = escopo_empresas(request)
    return empresas is None or protocolo_id in relatorios_bipagem.protocolos_visiveis(db, empresas, [protocolo_id])


@app.get("/api/bipagem/faturas/protocolos", dependencies=[Depends(exigir_tela_api("bipagem"))])
def api_faturas_protocolos(request: Request, db: Session = Depends(get_db)):
    # Sem o arquivo de cada protocolo: a lista só mostra número, data, tomador e
    # quantidade, e trazer os 50 arquivos a cada abertura da tela gastava a cota do banco.
    protocolos = relatorios_bipagem.listar_protocolos(db, escopo_empresas(request), 50)
    return {"protocolos": [_protocolo_to_dict(p) for p in protocolos]}


@app.get("/api/bipagem/faturas/protocolos/{protocolo_id}/arquivo", dependencies=[Depends(exigir_tela_api("bipagem"))])
def api_faturas_protocolo_arquivo(request: Request, protocolo_id: int, db: Session = Depends(get_db)):
    p = db.query(ProtocoloFatura).filter(ProtocoloFatura.id == protocolo_id).first()
    if not p or not p.arquivo or not _protocolo_permitido(request, db, protocolo_id):
        return JSONResponse({"erro": "Protocolo não encontrado."}, status_code=404)
    nome = "".join(c for c in (p.tomador_nome or "") if c.isalnum() or c == " ").strip().replace(" ", "_")[:40]
    data = relatorios_bipagem.data_br(p.criado_em).isoformat()
    # `preservar_espacos` de novo: protocolos gerados antes dessa correção
    # ficaram guardados com o defeito que faz o Excel pedir pra reparar.
    arquivo = relatorios_bipagem.preservar_espacos(p.arquivo)
    fatura = f"_fatura_{p.fatura.replace('/', '-')}" if p.fatura else ""
    return _xlsx_response(arquivo, f"protocolo_faturas_{p.id}_{nome}{fatura}_{data}.xlsx")


@app.delete("/api/bipagem/faturas/protocolos/{protocolo_id}", dependencies=[Depends(exigir_tela_api("bipagem"))])
def api_faturas_desfazer_protocolo(request: Request, protocolo_id: int, db: Session = Depends(get_db)):
    """Desfaz um protocolo gerado por engano -- os CT-e dele voltam a ficar
    pendentes de protocolo."""
    if not _protocolo_permitido(request, db, protocolo_id) or not relatorios_bipagem.desfazer_protocolo(db, protocolo_id):
        return JSONResponse({"erro": "Protocolo não encontrado."}, status_code=404)
    return {"ok": True}


_COLUNAS_BIPAGEM = [
    ("Chave de acesso", "chave"),
    ("Tipo", "tipo"),
    ("CT-e", "numero"),
    ("Série", "serie"),
    ("CNPJ emitente", "cnpj_emitente_fmt"),
    ("NF", "notas_fiscais"),
    ("CT-e parceiro", "cte_redespacho"),
    ("Emissão", "emissao"),
    ("Remetente", "remetente"),
    ("Destinatário", "destinatario"),
    ("Cidade destino", "cidade_dest"),
    ("UF", "uf_dest"),
    ("Status", "status"),
    ("Na base?", "encontrado"),
]


@app.post("/api/bipagem/exportar", dependencies=[Depends(exigir_tela_api("bipagem"))])
def api_bipagem_exportar(request: Request, payload: dict, db: Session = Depends(get_db)):
    leituras = [str(x) for x in (payload.get("leituras") or [])][:2000]
    empresas = escopo_empresas(request)
    linhas = []
    for leitura in leituras:
        r = _resultado_bipagem(db, leitura, empresas)
        if not r["ok"]:
            linha = [None] * len(_COLUNAS_BIPAGEM)
            linha[0], linha[-2], linha[-1] = leitura, r["erro"], "Não"
            linhas.append(linha)
            continue
        linha = []
        for _, campo in _COLUNAS_BIPAGEM:
            v = r.get(campo)
            linha.append(("Sim" if v else "Não") if campo == "encontrado" else v)
        linhas.append(linha)
    # Chave como texto ("texto" no builder) -- senão o Excel mostra em notação científica.
    larguras = (48, 8, 10, 7, 20, 18, 16, 12, 34, 34, 20, 5, 8, 9)
    tipos = ("texto", "centro", "texto", "centro", "texto", "texto", "texto", "data", "texto", "texto",
             "texto", "centro", "centro", "centro")
    colunas = [planilha_marca.Coluna(titulo, w, t, cores={"Sim": "2E7D32", "Não": "C62828"} if campo == "encontrado" else {})
               for (titulo, campo), w, t in zip(_COLUNAS_BIPAGEM, larguras, tipos)]
    conteudo = planilha_marca.criar_planilha(
        "Bipagem de CT-e", "Conferência por leitura da chave de acesso", colunas, linhas,
        info=[("Leituras:", str(len(leituras))), ("Gerado em:", datetime.date.today())], aba="Bipagem")
    return _xlsx_response(conteudo, f"bipagem_{datetime.date.today().isoformat()}.xlsx")


# --------------------------------------------------- consulta de notas ----

@app.get("/consultas", response_class=HTMLResponse, dependencies=[Depends(exigir_tela_page("consultas"))])
def consultas_page(request: Request):
    return templates.TemplateResponse("consultas.html", {"request": request, "active": "consultas"})


# Tempo máximo que um job pode ficar "pendente" (workflow disparado, mas o
# run_consulta.py ainda não começou). O GitHub cancela por conta própria um
# job que não consegue máquina após ~15 min, e nesse caso nada atualiza o
# banco -- sem isso a linha ficaria "Na fila" para sempre.
_MINUTOS_MAX_PENDENTE = 20
# Tempo máximo sem sinal de vida de um job "processando" -- o script avisa a
# cada NF consultada (poucos segundos cada), então 15 min parado = morreu.
_MINUTOS_MAX_SEM_SINAL = 15


def _jobs_sem_arquivo(db: Session):
    """Consulta de ConsultaJob sem o .xlsx original (`arquivo_original`, dezenas
    de KB por linha): a lista e o acompanhamento (a cada 6 s) só precisam do
    resumo, e carregar o arquivo de 30 consultas a cada abertura era o que
    mais gastava transferência do banco das consultas."""
    return db.query(ConsultaJob).options(defer(ConsultaJob.arquivo_original))


def _expirar_jobs_sem_iniciar(db: Session) -> None:
    limite = datetime.datetime.utcnow() - datetime.timedelta(minutes=_MINUTOS_MAX_PENDENTE)
    expirados = (
        _jobs_sem_arquivo(db)
        .filter(ConsultaJob.status == "pendente", ConsultaJob.criado_em < limite)
        .all()
    )
    for job in expirados:
        job.status = "erro"
        job.erro_mensagem = (
            f"A consulta não iniciou em {_MINUTOS_MAX_PENDENTE} minutos (o GitHub Actions "
            "não alocou uma máquina). Exclua e envie a planilha novamente."
        )
    limite_sinal = datetime.datetime.utcnow() - datetime.timedelta(minutes=_MINUTOS_MAX_SEM_SINAL)
    parados = (
        _jobs_sem_arquivo(db)
        .filter(ConsultaJob.status == "processando", ConsultaJob.ultimo_sinal < limite_sinal)
        .all()
    )
    for job in parados:
        job.status = "erro"
        job.erro_mensagem = (
            f"A consulta parou de responder há mais de {_MINUTOS_MAX_SEM_SINAL} minutos "
            "(o processamento no GitHub Actions foi interrompido). Exclua e envie a planilha novamente."
        )
    if expirados or parados:
        db.commit()


def _job_to_dict(job: ConsultaJob) -> dict:
    return {
        "id": job.id,
        # "Z" no final: criado_em é gravado em UTC (datetime.utcnow), mas
        # sem isso o navegador interpreta a string como horário local e
        # exibe 3h adiantado (sem descontar o fuso de Brasília).
        "criado_em": job.criado_em.isoformat() + "Z" if job.criado_em else None,
        "nome_arquivo": job.nome_arquivo,
        "coluna_nf": job.coluna_nf,  # coluna(s) de NF detectada(s), mostrada na tabela
        "status": job.status,
        "total_itens": job.total_itens,
        "processados": job.processados,
        "erro_mensagem": job.erro_mensagem,
    }


@app.get("/api/consultas", dependencies=[Depends(exigir_tela_api("consultas"))])
def api_consultas_list(db: Session = Depends(get_db)):
    _expirar_jobs_sem_iniciar(db)
    jobs = _jobs_sem_arquivo(db).order_by(ConsultaJob.criado_em.desc()).limit(30).all()
    return {"jobs": [_job_to_dict(j) for j in jobs]}


@app.get("/api/consultas/{job_id}", dependencies=[Depends(exigir_tela_api("consultas"))])
def api_consultas_status(job_id: int, db: Session = Depends(get_db)):
    _expirar_jobs_sem_iniciar(db)
    job = _jobs_sem_arquivo(db).filter(ConsultaJob.id == job_id).first()
    if not job:
        return JSONResponse({"erro": "Job não encontrado."}, status_code=404)
    return _job_to_dict(job)


@app.delete("/api/consultas/{job_id}", dependencies=[Depends(exigir_tela_api("consultas"))])
def api_consultas_delete(job_id: int, db: Session = Depends(get_db)):
    job = _jobs_sem_arquivo(db).filter(ConsultaJob.id == job_id).first()
    if not job:
        return JSONResponse({"erro": "Job não encontrado."}, status_code=404)
    db.query(ConsultaItem).filter(ConsultaItem.job_id == job_id).delete()
    db.delete(job)
    db.commit()
    return {"ok": True}


def _primeira_nf(valor) -> str:
    """Às vezes a célula tem mais de uma NF (mesmo conhecimento, notas
    diferentes), ex.: "59185 / 59186" -- usa só a primeira para a consulta
    (o valor original completo continua preservado em `linha_original`)."""
    texto = str(valor).strip()
    return re.split(r"[/,;-]", texto)[0].strip()


def _normalizar_cabecalho(s) -> str:
    texto = unicodedata.normalize("NFD", str(s or ""))
    texto = "".join(c for c in texto if unicodedata.category(c) != "Mn")
    texto = texto.lower()
    texto = re.sub(r"[-_/]+", " ", texto)
    return re.sub(r"\s+", " ", texto).strip()


def _detectar_coluna(cabecalho: list[str], testar) -> str | None:
    for c in cabecalho:
        if testar(_normalizar_cabecalho(c)):
            return c
    return None


def _detectar_coluna_nf(cabecalho: list[str]) -> str | None:
    return _detectar_coluna(cabecalho, lambda n: re.search(r"\bnotas?\b|\bnf\b", n) is not None)


def _detectar_coluna_remetente(cabecalho: list[str]) -> str | None:
    return _detectar_coluna(cabecalho, lambda n: re.search(r"\bremetente\b", n) is not None)


def _detectar_coluna_destinatario(cabecalho: list[str]) -> str | None:
    def testar(n: str) -> bool:
        if re.search(r"\bdestinatario\b", n):
            return True
        # Padrão comum em exportações do próprio GW: "NM_ENTREGA_..._CLIENTES".
        return "entrega" in n and "cliente" in n

    return _detectar_coluna(cabecalho, testar)


def _detectar_coluna_tomador(cabecalho: list[str]) -> str | None:
    """Tomador do serviço (quem contrata/paga o frete) -- ex: "Cliente
    Pagador", "Tomador". Não é extraído da tela do GW (que só mostra
    remetente/destinatário/consignatário), mas na prática costuma ser um
    deles, então serve como mais um candidato pra validar o CT-e achado."""
    return _detectar_coluna(cabecalho, lambda n: re.search(r"\btomador\b|\bpagador\b", n) is not None)


def _detectar_coluna_consignatario(cabecalho: list[str]) -> str | None:
    """Consignatário (o tomador na tela do GW) -- ex: "Consignatário"."""
    return _detectar_coluna(cabecalho, lambda n: re.search(r"\bconsignat", n) is not None)


def _detectar_coluna_cliente(cabecalho: list[str]) -> str | None:
    """Fallback quando a planilha nem separa remetente/destinatário/tomador
    -- só tem uma coluna genérica "Cliente" dizendo de quem é o embarque."""
    return _detectar_coluna(cabecalho, lambda n: re.search(r"\bcliente\b", n) is not None)


@app.post("/api/consultas", dependencies=[Depends(exigir_tela_api("consultas"))])
async def api_consultas_create(
    arquivo: UploadFile,
    db: Session = Depends(get_db),
):
    conteudo = await arquivo.read()
    try:
        wb = openpyxl.load_workbook(io.BytesIO(conteudo), data_only=True)
    except Exception:
        return JSONResponse({"erro": "Não consegui ler o arquivo. Confirme que é um .xlsx válido."}, status_code=400)

    job = ConsultaJob(
        nome_arquivo=arquivo.filename,
        status="pendente",
        arquivo_original=conteudo,
    )
    db.add(job)
    db.flush()

    # Cada aba/guia é conferida e processada separadamente -- se a
    # planilha tiver mais de uma, todas com coluna de nota fiscal
    # detectável entram na consulta (não só a primeira/ativa).
    colunas_nf_detectadas: list[str] = []
    total = 0
    for nome_aba in wb.sheetnames:
        ws = wb[nome_aba]
        linhas = list(ws.iter_rows(values_only=True))
        if not linhas:
            continue

        cabecalho = [str(c).strip() if c is not None else "" for c in linhas[0]]
        coluna_nf = _detectar_coluna_nf(cabecalho)
        if not coluna_nf:
            continue  # essa aba não tem coluna de nota fiscal -- pula
        idx_nf = cabecalho.index(coluna_nf)
        colunas_nf_detectadas.append(coluna_nf)

        colunas_validacao = [
            _detectar_coluna_remetente(cabecalho),
            _detectar_coluna_destinatario(cabecalho),
            _detectar_coluna_tomador(cabecalho),
            _detectar_coluna_consignatario(cabecalho),
            _detectar_coluna_cliente(cabecalho),
        ]

        for i, row in enumerate(linhas[1:], start=1):
            if row is None or all(c is None for c in row):
                continue
            nf_valor = row[idx_nf] if idx_nf < len(row) else None
            if nf_valor is None or str(nf_valor).strip() == "":
                continue
            linha_dict = {cabecalho[c]: row[c] for c in range(len(cabecalho)) if cabecalho[c] and c < len(row)}
            nomes = [
                str(linha_dict[coluna]) for coluna in colunas_validacao
                if coluna and linha_dict.get(coluna) not in (None, "")
            ]
            item = ConsultaItem(
                job_id=job.id,
                aba=nome_aba,
                linha_idx=i,
                linha_original=json.dumps(linha_dict, ensure_ascii=False, default=str),
                nf_numero=_primeira_nf(nf_valor),
                nomes_esperados=json.dumps(nomes, ensure_ascii=False) if nomes else None,
            )
            db.add(item)
            total += 1

    if not colunas_nf_detectadas:
        db.rollback()
        abas = ", ".join(wb.sheetnames)
        return JSONResponse(
            {"erro": f"Não encontrei uma coluna de nota fiscal em nenhuma aba da planilha (abas: {abas})."},
            status_code=400,
        )
    if total == 0:
        db.rollback()
        return JSONResponse({"erro": "Nenhuma linha com nota fiscal preenchida na planilha."}, status_code=400)

    job.coluna_nf = ", ".join(sorted(set(colunas_nf_detectadas)))
    job.total_itens = total
    db.commit()

    resultado = _dispatch_workflow("consulta.yml", inputs={"job_id": str(job.id)})
    if not resultado["ok"]:
        job.status = "erro"
        job.erro_mensagem = resultado["erro"][:490]
        db.commit()
        return JSONResponse({"erro": resultado["erro"]}, status_code=502)

    return {"ok": True, "job_id": job.id, "total_itens": total}


_COLUNAS_NOVAS = ["CT-e", "Status Entrega", "Previsão Entrega", "Data Entrega", "Encontrado?", "Observação"]
# Azul, Ênfase 1, mais claro 60% -- cor padrão do tema do Excel/Office.
_FILL_DADOS_GW = PatternFill(fill_type="solid", start_color="FFB4C7E7", end_color="FFB4C7E7")


def _clonar_estilo_linha(ws, linha_origem: int, linha_destino: int, num_colunas: int):
    """Copia a formatação (fonte, borda, preenchimento, alinhamento) de uma
    linha para outra -- usado ao inserir linhas extras (NF com mais de um
    CT-e), pra manter o visual igual ao da linha original."""
    for col in range(1, num_colunas + 1):
        origem = ws.cell(row=linha_origem, column=col)
        destino = ws.cell(row=linha_destino, column=col)
        destino.font = copy(origem.font)
        destino.border = copy(origem.border)
        destino.fill = copy(origem.fill)
        destino.alignment = copy(origem.alignment)
        destino.number_format = origem.number_format
    if linha_origem in ws.row_dimensions:
        ws.row_dimensions[linha_destino].height = ws.row_dimensions[linha_origem].height


def _nome_arquivo_resultado(job: ConsultaJob) -> str:
    """Nome do arquivo baixado: o mesmo da planilha enviada + "_resultado"
    (ex: planilha1.xlsx -> planilha1_resultado.xlsx)."""
    base = re.split(r"[\/\\]", job.nome_arquivo or "")[-1]
    base = re.sub(r"\.xlsx$", "", base, flags=re.IGNORECASE)
    base = re.sub(r'[\x00-\x1f"]', "", base).strip()
    return f"{base or f'consulta_{job.id}'}_resultado.xlsx"


def _content_disposition(nome: str) -> str:
    """Cabeçalho de download aceitando acentos no nome (RFC 5987), com um
    fallback ASCII para clientes antigos."""
    ascii_nome = unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode("ascii") or "resultado.xlsx"
    return f"attachment; filename=\"{ascii_nome}\"; filename*=UTF-8''{quote(nome)}"


@app.get("/api/consultas/{job_id}/arquivo", dependencies=[Depends(exigir_tela_api("consultas"))])
def api_consultas_arquivo(job_id: int, db: Session = Depends(get_db)):
    job = db.query(ConsultaJob).filter(ConsultaJob.id == job_id).first()
    if not job:
        return JSONResponse({"erro": "Job não encontrado."}, status_code=404)
    if not job.arquivo_original:
        return JSONResponse({"erro": "Arquivo original desta consulta não está mais disponível."}, status_code=404)

    itens = (
        db.query(ConsultaItem)
        .filter(ConsultaItem.job_id == job_id)
        .order_by(ConsultaItem.linha_idx.asc(), ConsultaItem.id.asc())
        .all()
    )

    wb = openpyxl.load_workbook(io.BytesIO(job.arquivo_original))

    # Agrupa por aba e, dentro de cada aba, por linha_idx (linha original
    # daquela aba) preservando a ordem de inserção -- cada grupo pode ter
    # mais de um item (NF com mais de um CT-e). `aba` é `None` em consultas
    # antigas (de antes de suportar múltiplas abas) -- trata como a
    # primeira/única aba da planilha.
    por_aba: dict[str, dict[int, list[ConsultaItem]]] = {}
    for item in itens:
        aba = item.aba or wb.sheetnames[0]
        por_aba.setdefault(aba, {}).setdefault(item.linha_idx, []).append(item)

    for aba, grupos in por_aba.items():
        if aba not in wb.sheetnames:
            continue  # aba renomeada/removida desde o upload -- ignora com segurança
        ws = wb[aba]
        max_col_original = ws.max_column

        cabecalho_estilo = ws.cell(row=1, column=max_col_original)
        for offset, titulo in enumerate(_COLUNAS_NOVAS, start=1):
            celula = ws.cell(row=1, column=max_col_original + offset, value=titulo)
            celula.font = copy(cabecalho_estilo.font)
            celula.border = copy(cabecalho_estilo.border)
            celula.fill = copy(cabecalho_estilo.fill)
            celula.alignment = copy(cabecalho_estilo.alignment)
            ws.column_dimensions[celula.column_letter].width = 16

        total_colunas = max_col_original + len(_COLUNAS_NOVAS)

        def _escrever_resultado(linha_planilha: int, item: ConsultaItem, ws=ws, max_col_original=max_col_original):
            valores = [item.cte, item.status_entrega, item.previsao_entrega, item.data_entrega,
                       "Sim" if item.encontrado else ("Falha na consulta" if item.erro else "Não"),
                       item.observacao]
            for offset, valor in enumerate(valores, start=1):
                celula = ws.cell(row=linha_planilha, column=max_col_original + offset, value=valor)
                celula.fill = _FILL_DADOS_GW

        # Processa das últimas linhas para as primeiras: inserir linhas
        # extras (NF com mais de um CT-e) desloca tudo abaixo, então
        # precisa ir de baixo pra cima para não bagunçar a posição das
        # linhas ainda não processadas.
        for linha_idx in sorted(grupos.keys(), reverse=True):
            grupo = grupos[linha_idx]
            linha_planilha = linha_idx + 1  # linha 1 é o cabeçalho
            primeiro, *extras = grupo
            _escrever_resultado(linha_planilha, primeiro)

            valores_originais = [ws.cell(row=linha_planilha, column=c).value for c in range(1, max_col_original + 1)]
            insercao = linha_planilha + 1
            for extra in extras:
                ws.insert_rows(insercao)
                _clonar_estilo_linha(ws, linha_planilha, insercao, total_colunas)
                for c, valor in enumerate(valores_originais, start=1):
                    ws.cell(row=insercao, column=c, value=valor)
                _escrever_resultado(insercao, extra)
                insercao += 1

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)

    nome_saida = _nome_arquivo_resultado(job)
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": _content_disposition(nome_saida)},
    )
