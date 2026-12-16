(function () {
  "use strict";

  // O leitor de código de barras USB funciona como um teclado: "digita" os
  // 44 dígitos e manda Enter. Cada Enter no campo = uma leitura.
  const fLeitura = document.getElementById("f-leitura");
  const feedback = document.getElementById("bip-feedback");
  const tbody = document.getElementById("bip-body");
  const vazio = document.getElementById("bip-vazio");
  const count = document.getElementById("bip-count");
  const btnExportar = document.getElementById("btn-exportar");
  const btnLimpar = document.getElementById("btn-limpar");
  const pendBody = document.getElementById("pend-body");
  const pendVazio = document.getElementById("pend-vazio");
  const protBody = document.getElementById("prot-body");
  const protVazio = document.getElementById("prot-vazio");
  const btnControle = document.getElementById("btn-controle");
  const fTomador = document.getElementById("f-tomador");
  const fMes = document.getElementById("f-mes");
  const fResponsavel = document.getElementById("f-responsavel");

  const STATUS_LABEL = { PE: "Pendente", DP: "Entregue no prazo", FPE: "Entregue fora do prazo" };
  // Lista da tela (guardada no navegador pra não perder a conferência se a
  // página recarregar). O registro que vale para os relatórios fica no
  // servidor -- o mesmo bip serve pro controle e pro protocolo.
  // Cada analista tem a sua lista (o navegador pode ser compartilhado e cada
  // um só pode ver CT-e das próprias empresas); o supervisor usa a de sempre.
  const bipRoot = document.getElementById("bip-root");
  const ANALISTA = bipRoot ? bipRoot.dataset.analista : "";
  const STORAGE_KEY = ANALISTA ? "bipagem:itens@" + ANALISTA : "bipagem:itens";
  let itens = [];

  function lerStorage(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  function gravarStorage(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* sem storage */ } }
  function lerLista(k) {
    try { return JSON.parse(lerStorage(k)) || []; } catch (e) { return []; }
  }
  function carregar() {
    // Junta as listas antigas, de quando comprovantes e faturas eram
    // bipados separadamente.
    const lista = lerLista(STORAGE_KEY);
    if (ANALISTA) return lista;
    ["bipagem:itens:comprovante", "bipagem:itens:fatura"].forEach(function (k) {
      lerLista(k).forEach(function (x) {
        if (!lista.some(function (y) { return y.chave === x.chave; })) lista.push(x);
      });
      try { localStorage.removeItem(k); } catch (e) { /* sem storage */ }
    });
    try { localStorage.removeItem("bipagem:finalidade"); } catch (e) { /* sem storage */ }
    return lista;
  }
  function salvar() { gravarStorage(STORAGE_KEY, JSON.stringify(itens)); }

  function esc(s) { const d = document.createElement("div"); d.textContent = s == null ? "" : String(s); return d.innerHTML; }
  function vazioSe(v) { return v ? esc(v) : '<span class="bip-muted">—</span>'; }

  function mostrarFeedback(tipo, html) {
    feedback.className = "bip-feedback show " + tipo;
    feedback.innerHTML = html;
  }

  function render() {
    tbody.innerHTML = itens.map(function (r, i) {
      const n = itens.length - i;
      const status = r.encontrado
        ? esc(STATUS_LABEL[r.status] || r.status || "—")
        : '<span class="bip-muted">Não está na base</span>';
      return (
        '<tr class="' + (r.encontrado ? "" : "bip-row-warn") + '">' +
          '<td class="num">' + n + '</td>' +
          '<td class="num"><strong>' + esc(r.numero) + '</strong>' +
            (r.tipo && r.tipo !== "CT-e" ? ' <span class="bip-tag">' + esc(r.tipo) + '</span>' : "") +
            (r.via_parceiro ? ' <span class="bip-tag" title="Bipado pelo DACTE do parceiro (CT-e ' + esc(r.cte_parceiro_bipado) + ')">via parceiro</span>' : "") +
            (r.via_nf ? ' <span class="bip-tag" title="Bipado pela NF ' + esc(r.nf_bipada) + '">via NF</span>' : "") +
            (r.protocolo_id ? ' <span class="bip-tag faturado" title="Já entrou no protocolo de faturas nº ' + esc(r.protocolo_id) + '">Protocolo nº ' + esc(r.protocolo_id) + '</span>' : "") + '</td>' +
          '<td class="num">' + esc(r.serie) + '</td>' +
          '<td class="num">' + vazioSe(r.notas_fiscais) + '</td>' +
          '<td class="num">' + vazioSe(r.cte_redespacho) + '</td>' +
          '<td>' + vazioSe(r.consignatario) + '</td>' +
          '<td>' + vazioSe(r.destinatario) + '</td>' +
          '<td>' + status + '</td>' +
          '<td><button class="btn bip-remover" type="button" data-chave="' + esc(r.chave) + '" title="Desfazer este bip">✕</button></td>' +
        '</tr>'
      );
    }).join("");
    vazio.style.display = itens.length ? "none" : "";
    count.textContent = itens.length ? itens.length + " CT-e" : "";
    btnExportar.disabled = btnLimpar.disabled = !itens.length;
  }

  async function processar(leitura) {
    mostrarFeedback("info", "Consultando…");
    let r;
    try {
      const resp = await fetch("/api/bipagem", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ leitura: leitura }),
      });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      r = await resp.json();
    } catch (e) {
      mostrarFeedback("erro", "Falha na consulta (" + esc(e.message) + "). Bipe de novo.");
      return;
    }

    if (!r.ok) {
      mostrarFeedback("erro", esc(r.erro));
      return;
    }

    if (!fTomador.value) selecionarTomador(idTomador(r));

    // Bipar de novo um que já está na tela atualiza a linha com os dados
    // atuais do banco (ex: NF/parceiro que chegaram numa sincronização
    // depois do primeiro bip).
    const pos = itens.findIndex(function (x) { return x.chave === r.chave; });
    if (pos >= 0) itens[pos] = r;
    else itens.unshift(r);
    salvar();
    render();
    agendarFaturas();
    if (r.duplicado) {
      const quando = new Date(r.bipado_em).toLocaleString("pt-BR", { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" });
      const noProtocolo = r.protocolo_id ? " Já está no protocolo de faturas nº " + esc(r.protocolo_id) + "." : "";
      mostrarFeedback("aviso", esc(r.tipo || "CT-e") + " <strong>" + esc(r.numero) + "</strong> já tinha sido bipado (" + esc(quando) + ")." + noProtocolo);
      return;
    }

    const partes = [esc(r.tipo || "CT-e") + " <strong>" + esc(r.numero) + "</strong> (série " + esc(r.serie) + ")"];
    if (r.via_parceiro) {
      partes[0] = "CT-e do parceiro <strong>" + esc(r.cte_parceiro_bipado) + "</strong> → nosso " + partes[0];
    } else if (r.via_nf) {
      partes[0] = "NF <strong>" + esc(r.nf_bipada) + "</strong> → nosso " + partes[0];
    }
    if (r.encontrado) {
      partes.push("NF: <strong>" + (r.notas_fiscais ? esc(r.notas_fiscais) : "—") + "</strong>");
      if (r.cte_redespacho) partes.push("CT-e parceiro: <strong>" + esc(r.cte_redespacho) + "</strong>");
      if (r.consignatario) partes.push("Tomador: " + esc(r.consignatario));
      mostrarFeedback("ok", partes.join(" · "));
    } else {
      if (r.emitente_externo) {
        partes.push("emitente " + esc(r.cnpj_emitente_fmt) + " não é filial nossa -- se for o DACTE do parceiro, nenhum CT-e nosso tem esse número como redespacho na base sincronizada");
      } else {
        partes.push("não está na base sincronizada (emissão " + esc(r.emissao_aamm) + ", emitente " + esc(r.cnpj_emitente_fmt) + ")");
      }
      mostrarFeedback("aviso", partes.join(" · "));
    }
  }

  let timerAuto = null;

  function enviarCampo() {
    clearTimeout(timerAuto);
    const leitura = fLeitura.value.trim();
    fLeitura.value = "";
    if (leitura) processar(leitura);
  }

  fLeitura.addEventListener("keydown", function (ev) {
    if (ev.key !== "Enter" && ev.key !== "Tab") return;
    ev.preventDefault();
    enviarCampo();
  });

  // Leitor configurado sem Enter/Tab no final: quando o campo já tem uma
  // chave completa (44 dígitos, ou a URL do QR Code com chCTe=) e o leitor
  // parou de "digitar", processa sozinho.
  fLeitura.addEventListener("input", function () {
    clearTimeout(timerAuto);
    const v = fLeitura.value.trim();
    if (/^\d{44}$/.test(v) || /chCTe=\d{44}/i.test(v)) timerAuto = setTimeout(enviarCampo, 300);
  });

  // Mantém o foco no campo -- quem bipa em sequência não quer ter que
  // clicar de novo depois de cada leitura.
  document.addEventListener("click", function (ev) {
    if (!ev.target.closest("button, a, input, select, textarea, label")) fLeitura.focus();
  });

  tbody.addEventListener("click", async function (ev) {
    const btn = ev.target.closest(".bip-remover");
    if (!btn) return;
    const chave = btn.dataset.chave;
    try {
      const resp = await fetch("/api/bipagem?chave=" + encodeURIComponent(chave), {
        method: "DELETE",
        credentials: "same-origin",
      });
      if (!resp.ok) {
        let msg = "HTTP " + resp.status;
        try { msg = (await resp.json()).erro || msg; } catch (e) { /* resposta não-JSON */ }
        throw new Error(msg);
      }
    } catch (e) {
      mostrarFeedback("erro", "Não consegui desfazer o bip: " + esc(e.message));
      return;
    }
    itens = itens.filter(function (x) { return x.chave !== chave; });
    salvar();
    render();
    agendarFaturas();
    fLeitura.focus();
  });

  btnLimpar.addEventListener("click", function () {
    // Só limpa a tela -- os bips continuam registrados (o controle de
    // comprovantes continua mostrando esses CT-e como "Recebido").
    if (!confirm("Limpar os " + itens.length + " CT-e da tela? Os bips continuam registrados.")) return;
    itens = [];
    salvar();
    render();
    feedback.className = "bip-feedback";
    fLeitura.focus();
  });

  async function baixar(url, opcoes, nomePadrao, botao) {
    botao.disabled = true;
    try {
      const resp = await fetch(url, Object.assign({ credentials: "same-origin" }, opcoes));
      if (!resp.ok) {
        let msg = "HTTP " + resp.status;
        try { msg = (await resp.json()).erro || msg; } catch (e) { /* resposta não-JSON */ }
        throw new Error(msg);
      }
      const nome = ((resp.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/) || [])[1] || nomePadrao;
      const blob = await resp.blob();
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = nome;
      a.click();
      URL.revokeObjectURL(a.href);
    } catch (e) {
      mostrarFeedback("erro", "Falha ao gerar o arquivo: " + esc(e.message));
    } finally {
      botao.disabled = false;
      render();
    }
  }

  function chavesEmOrdem() {
    // Reconsulta no servidor em vez de usar o que está na tela -- se uma
    // sincronização rodou no meio da conferência, sai o dado atual.
    return itens.slice().reverse().map(function (x) { return x.chave; });
  }

  function postJson(corpo) {
    return { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(corpo) };
  }

  btnExportar.addEventListener("click", function () {
    baixar("/api/bipagem/exportar", postJson({ leituras: chavesEmOrdem() }), "bipagem.xlsx", btnExportar);
  });

  // ---------------------------------------------- protocolo de faturas ----

  function fmtDataHora(iso) {
    return new Date(iso).toLocaleString("pt-BR", { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" });
  }

  function baixarProtocolo(id, botao) {
    return baixar("/api/bipagem/faturas/protocolos/" + id + "/arquivo", {}, "protocolo_faturas_" + id + ".xlsx", botao);
  }

  // Bipando em sequência, atualiza a lista de pendentes uma vez só, 1,5 s depois do último
  // bip, e no máximo uma vez a cada 10 s (cada atualização lê os CT-e de todos os bips
  // pendentes no banco). Bipar ou remover um bip só muda os pendentes; a lista de
  // protocolos só muda ao gerar ou desfazer um protocolo.
  const ESPERA_FATURAS_MS = 1500;
  const INTERVALO_FATURAS_MS = 10000;
  let faturasTimer = null;
  let faturasUltima = 0;
  function agendarFaturas() {
    clearTimeout(faturasTimer);
    const espera = Math.max(ESPERA_FATURAS_MS, faturasUltima + INTERVALO_FATURAS_MS - Date.now());
    faturasTimer = setTimeout(function () { carregarFaturas(true); }, espera);
  }

  async function carregarFaturas(soPendentes) {
    clearTimeout(faturasTimer);
    faturasTimer = null;
    faturasUltima = Date.now();
    try {
      const [rp, rh] = await Promise.all([
        fetch("/api/bipagem/faturas/pendentes", { credentials: "same-origin" }),
        soPendentes ? null : fetch("/api/bipagem/faturas/protocolos", { credentials: "same-origin" }),
      ]);
      if (!rp.ok || (rh && !rh.ok)) throw new Error("HTTP " + (rp.ok ? rh.status : rp.status));
      const pendentes = (await rp.json()).pendentes || [];
      const protocolos = rh ? (await rh.json()).protocolos || [] : null;

      pendBody.innerHTML = pendentes.map(function (g) {
        const rotulo = g.cnpj_raiz ? g.nome + " (" + g.cnpj_raiz + ")" : g.nome;
        return (
          "<tr>" +
            "<td>" + esc(rotulo) + "</td>" +
            '<td class="num">' + esc(g.quantidade) + "</td>" +
            '<td class="bip-acoes">' +
              '<button class="btn bip-por-fatura" type="button" data-tomador="' + esc(g.id) + '" data-nome="' + esc(g.nome) + '" title="Envie o PDF de uma ou mais faturas do GW: sai um protocolo por fatura, só com os CT-e dela">Por fatura (PDF)</button> ' +
              '<button class="btn-primary bip-gerar" type="button" data-tomador="' + esc(g.id) + '" data-nome="' + esc(g.nome) + '" data-qtd="' + esc(g.quantidade) + '">Gerar protocolo</button>' +
            '</td>' +
          "</tr>"
        );
      }).join("");
      pendVazio.style.display = pendentes.length ? "none" : "";

      if (!protocolos) return;
      protBody.innerHTML = protocolos.map(function (p) {
        return (
          "<tr>" +
            '<td class="num"><strong>' + esc(p.id) + "</strong></td>" +
            "<td>" + esc(fmtDataHora(p.criado_em)) + "</td>" +
            "<td>" + esc(p.tomador_nome) + (p.fatura ? ' <span class="bip-tag" title="Só os CT-e desta fatura">Fatura ' + esc(p.fatura) + "</span>" : "") + "</td>" +
            '<td class="num">' + esc(p.quantidade) + "</td>" +
            '<td class="bip-acoes">' +
              '<button class="btn bip-baixar" type="button" data-id="' + esc(p.id) + '">Baixar</button> ' +
              '<button class="btn bip-desfazer" type="button" data-id="' + esc(p.id) + '" data-qtd="' + esc(p.quantidade) + '" title="Devolve os CT-e deste protocolo para os pendentes">Desfazer</button>' +
            "</td>" +
          "</tr>"
        );
      }).join("");
      protVazio.style.display = protocolos.length ? "none" : "";
    } catch (e) {
      pendBody.innerHTML = "";
      pendVazio.style.display = "";
      pendVazio.textContent = "Falha ao carregar os pendentes (" + e.message + ").";
    }
  }

  // Marca na lista da tela os CT-e que acabaram de entrar num protocolo.
  function marcarFaturados(chaves, protocoloId) {
    const conjunto = new Set(chaves || []);
    itens.forEach(function (x) { if (conjunto.has(x.chave)) x.protocolo_id = protocoloId; });
    salvar();
    render();
  }

  // Protocolo por fatura: um PDF de fatura do GW por protocolo -- só os CT-e
  // pendentes do tomador que estão na fatura; o resto continua pendente.
  const inputFaturas = document.createElement("input");
  inputFaturas.type = "file";
  inputFaturas.accept = "application/pdf,.pdf";
  inputFaturas.multiple = true;
  inputFaturas.hidden = true;
  document.body.appendChild(inputFaturas);
  let faturaAlvo = null;

  function textoResumo(r) {
    const partes = [esc(r.no_protocolo) + " de " + esc(r.total_fatura) + " CT-e da fatura entraram"];
    if (r.em_outro_protocolo) partes.push(esc(r.em_outro_protocolo) + " já estavam no protocolo nº " + esc(r.outros_protocolos.join(", ")));
    if (r.pendentes_fora) partes.push(esc(r.pendentes_fora) + " bipados de outro tomador ou fora das suas empresas");
    if (r.nao_bipados) {
      const lista = r.nao_bipados_lista.slice(0, 30).join(", ") + (r.nao_bipados > 30 ? "…" : "");
      partes.push('<span title="' + esc(r.nao_bipados_lista.join(", ")) + '">' + esc(r.nao_bipados) + " ainda não bipados (" + esc(lista) + ")</span>");
    }
    return partes.join(" · ");
  }

  inputFaturas.addEventListener("change", async function () {
    const arquivos = Array.from(inputFaturas.files || []);
    inputFaturas.value = "";
    const alvo = faturaAlvo;
    if (!arquivos.length || !alvo) return;
    if (!confirm("Gerar " + arquivos.length + (arquivos.length > 1 ? " protocolos" : " protocolo") + " de " + alvo.nome +
      ", um por fatura, só com os CT-e pendentes de cada fatura? Os que entrarem saem dos pendentes.")) return;
    const linhas = [];
    for (const arq of arquivos) {
      mostrarFeedback("info", "Lendo " + esc(arq.name) + "…" + (linhas.length ? "<br>" + linhas.join("<br>") : ""));
      const fd = new FormData();
      fd.append("tomador", alvo.tomador);
      fd.append("arquivo", arq);
      try {
        const resp = await fetch("/api/bipagem/faturas/protocolos/por-fatura", { method: "POST", credentials: "same-origin", body: fd });
        const body = await resp.json();
        if (!resp.ok) {
          linhas.push("✗ " + esc(arq.name) + ": " + esc(body.erro || "HTTP " + resp.status) + (body.resumo ? " (" + textoResumo(body.resumo) + ")" : ""));
          continue;
        }
        marcarFaturados(body.chaves, body.id);
        linhas.push("✓ Fatura " + esc(body.fatura) + " → protocolo nº <strong>" + esc(body.id) + "</strong>: " + textoResumo(body.resumo));
        await baixarProtocolo(body.id, alvo.botao);
      } catch (e) {
        linhas.push("✗ " + esc(arq.name) + ": " + esc(e.message));
      }
    }
    mostrarFeedback(linhas.some(function (l) { return l.startsWith("✗"); }) ? "aviso" : "ok", linhas.join("<br>"));
    await carregarFaturas();
  });

  pendBody.addEventListener("click", async function (ev) {
    const porFatura = ev.target.closest(".bip-por-fatura");
    if (porFatura) {
      faturaAlvo = { tomador: porFatura.dataset.tomador, nome: porFatura.dataset.nome, botao: porFatura };
      inputFaturas.click();
      return;
    }
    const btn = ev.target.closest(".bip-gerar");
    if (!btn) return;
    if (faturasTimer) {
      // Há bips recentes ainda não somados na lista: atualiza antes de confirmar, para a
      // quantidade do aviso ser a verdadeira.
      await carregarFaturas(true);
      mostrarFeedback("aviso", "A lista de pendentes foi atualizada com os últimos bips. Confira a quantidade e clique em Gerar protocolo de novo.");
      return;
    }
    const msg = "Gerar o protocolo de faturas de " + btn.dataset.nome + " com " + btn.dataset.qtd +
      " CT-e? Eles saem dos pendentes e não entram no próximo protocolo.";
    if (!confirm(msg)) return;
    btn.disabled = true;
    try {
      const resp = await fetch("/api/bipagem/faturas/protocolos", Object.assign({ credentials: "same-origin" }, postJson({ tomador: btn.dataset.tomador })));
      const body = await resp.json();
      if (!resp.ok) throw new Error(body.erro || "HTTP " + resp.status);
      marcarFaturados(body.chaves, body.id);
      mostrarFeedback("ok", "Protocolo de faturas nº <strong>" + esc(body.id) + "</strong> gerado com " + esc(body.quantidade) + " CT-e (" + esc(body.tomador_nome) + ").");
      await carregarFaturas();
      await baixarProtocolo(body.id, btn);
    } catch (e) {
      mostrarFeedback("erro", "Falha ao gerar o protocolo: " + esc(e.message));
      btn.disabled = false;
    }
  });

  protBody.addEventListener("click", async function (ev) {
    const baixarBtn = ev.target.closest(".bip-baixar");
    if (baixarBtn) {
      baixarProtocolo(baixarBtn.dataset.id, baixarBtn);
      return;
    }
    const desfazerBtn = ev.target.closest(".bip-desfazer");
    if (!desfazerBtn) return;
    const id = desfazerBtn.dataset.id;
    if (!confirm("Desfazer o protocolo nº " + id + "? Os " + desfazerBtn.dataset.qtd + " CT-e dele voltam para os pendentes.")) return;
    desfazerBtn.disabled = true;
    try {
      const resp = await fetch("/api/bipagem/faturas/protocolos/" + id, { method: "DELETE", credentials: "same-origin" });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      itens.forEach(function (x) { if (String(x.protocolo_id) === String(id)) x.protocolo_id = null; });
      salvar();
      render();
      mostrarFeedback("ok", "Protocolo nº " + esc(id) + " desfeito -- os CT-e voltaram para os pendentes.");
      carregarFaturas();
    } catch (e) {
      mostrarFeedback("erro", "Falha ao desfazer o protocolo: " + esc(e.message));
      desfazerBtn.disabled = false;
    }
  });

  btnControle.addEventListener("click", function () {
    if (!fTomador.value || !fMes.value) {
      mostrarFeedback("erro", "Escolha o tomador e o mês do controle.");
      return;
    }
    gravarStorage("bipagem:responsavel", fResponsavel.value.trim());
    const qs = new URLSearchParams({ tomador: fTomador.value, mes: fMes.value, responsavel: fResponsavel.value.trim() });
    baixar("/api/bipagem/controle?" + qs.toString(), {}, "controle_comprovantes.xlsx", btnControle);
  });

  // Mesmo `id` de /api/bipagem/tomadores: raiz do CNPJ ou "nome:<nome>"
  // (CT-e sincronizado antes de existir a coluna de CNPJ do tomador).
  function idTomador(item) {
    if (item.cnpj_consignatario) return item.cnpj_consignatario.slice(0, 8);
    return item.consignatario ? "nome:" + item.consignatario.trim() : null;
  }

  function selecionarTomador(id) {
    if (id && Array.prototype.some.call(fTomador.options, function (o) { return o.value === id; })) fTomador.value = id;
  }

  async function carregarTomadores() {
    try {
      const resp = await fetch("/api/bipagem/tomadores", { credentials: "same-origin" });
      if (!resp.ok) {
        // Não mascara erro (sessão, servidor) como "base vazia".
        fTomador.innerHTML = '<option value="">Falha ao carregar tomadores (HTTP ' + resp.status + ')</option>';
        return;
      }
      const lista = (await resp.json()).tomadores || [];
      if (!lista.length) {
        fTomador.innerHTML = '<option value="">Nenhum CT-e na base ainda</option>';
        return;
      }
      fTomador.innerHTML = '<option value="">Escolha…</option>' + lista.map(function (t) {
        const rotulo = t.cnpj_raiz ? t.nome + " (" + t.cnpj_raiz + ")" : t.nome;
        return '<option value="' + esc(t.id) + '">' + esc(rotulo) + "</option>";
      }).join("");
      // Pré-seleciona o tomador mais frequente entre os bipados na tela.
      const freq = {};
      itens.forEach(function (x) { const k = idTomador(x); if (k) freq[k] = (freq[k] || 0) + 1; });
      const top = Object.keys(freq).sort(function (a, b) { return freq[b] - freq[a]; })[0];
      if (top) selecionarTomador(top);
    } catch (e) {
      fTomador.innerHTML = '<option value="">Falha ao carregar tomadores</option>';
    }
  }

  const hoje = new Date();
  fMes.value = hoje.getFullYear() + "-" + String(hoje.getMonth() + 1).padStart(2, "0");
  fResponsavel.value = lerStorage("bipagem:responsavel") || "";

  itens = carregar();
  salvar();
  render();
  fLeitura.focus();
  carregarTomadores();
  carregarFaturas();
})();
