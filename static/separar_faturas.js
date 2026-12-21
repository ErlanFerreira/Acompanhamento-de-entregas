// Separar CTE / Fatura: carrega os PDFs das faturas (lidos no servidor) e, a
// cada bip, mostra em qual fatura o conhecimento entrou. As faturas abertas e
// os CT-e já bipados ficam no banco até alguém finalizar a fatura: quem abrir
// a tela (em qualquer computador) continua de onde parou. O bip daqui vale
// também como o bip da Emissão de Protocolo (o CT-e fica pendente de protocolo).
(function () {
  "use strict";

  const CORES = ["#1d4ed8", "#15803d", "#7c3aed", "#0f766e", "#be185d", "#a16207", "#334155", "#0369a1"];
  const COR_VARIAS = "#c2410c", COR_NADA = "#b91c1c";

  const fArquivos = document.getElementById("sf-arquivos");
  const msg = document.getElementById("sf-msg");
  const lista = document.getElementById("sf-faturas");
  const entrada = document.getElementById("sf-leitura");
  const painel = document.getElementById("sf-painel");
  const faltamSec = document.getElementById("sf-faltam-sec");
  const faltamDiv = document.getElementById("sf-faltam");

  // {fatura, ano, cnpj_filial, cnpj_cliente, ctes: Set, cor, arquivo,
  //  separados: Set (CT-e já bipados), det: {cte: detalhes da base}}
  let faturas = [];
  const abertas = new Set();  // faturas com a lista de faltantes aberta

  // Contagem salva só no navegador pela versão anterior da tela: vai pro banco uma vez.
  const CHAVE_ANTIGA = "separarFaturas.v1";
  const ATUALIZAR_SEG = 15;

  async function api(url, opcoes) {
    const resp = await fetch(url, { credentials: "same-origin", ...(opcoes || {}) });
    if (resp.status === 401) throw new Error("sessão expirada -- entre de novo no painel");
    let r = {};
    try { r = await resp.json(); } catch (e) { /* sem corpo */ }
    if (!resp.ok) throw new Error(r.erro || r.detail || "HTTP " + resp.status);
    return r;
  }
  const postJson = (url, corpo) => api(url, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(corpo),
  });

  // Junta o que veio do banco com o que está na tela (sem perder os detalhes
  // já carregados). Devolve true se apareceu fatura nova sem a lista de CT-e.
  function aplicarAbertas(lista, comCtes) {
    const porId = new Map(faturas.map(f => [f.id, f]));
    const novas = [];
    let faltaLista = false;
    for (const r of lista) {
      let f = porId.get(r.id);
      if (!f) {
        if (!comCtes) { faltaLista = true; continue; }
        f = { det: {} };
        Object.assign(f, r, { ctes: new Set(r.ctes), separados: new Set(r.separados) });
        carregarDetalhes(f);
      } else {
        Object.assign(f, r, { ctes: comCtes ? new Set(r.ctes) : f.ctes, separados: new Set(r.separados) });
      }
      novas.push(f);
    }
    faturas = novas;
    faturas.forEach((f, i) => { f.cor = CORES[i % CORES.length]; });
    return faltaLista;
  }

  let atualizando = null;
  function atualizar(comCtes) {
    if (atualizando) return atualizando;
    atualizando = (async () => {
      try {
        const r = await api("/api/separar-faturas/abertas?ctes=" + (comCtes ? 1 : 0));
        if (aplicarAbertas(r.faturas || [], comCtes)) aplicarAbertas((await api("/api/separar-faturas/abertas?ctes=1")).faturas || [], true);
        renderFaturas();
        return true;
      } catch (e) {
        avisar("Não consegui buscar as faturas abertas: " + e.message, true);
        return false;
      } finally {
        atualizando = null;
      }
    })();
    return atualizando;
  }

  async function importarAntigas() {
    let salvas;
    try { salvas = JSON.parse(localStorage.getItem(CHAVE_ANTIGA) || "null"); } catch (e) { salvas = null; }
    if (!Array.isArray(salvas) || !salvas.length) return;
    try {
      for (const f of salvas) {
        if (f && f.fatura && Array.isArray(f.ctes)) await postJson("/api/separar-faturas/importar", f);
      }
      localStorage.removeItem(CHAVE_ANTIGA);
    } catch (e) {
      avisar("Não consegui passar para o banco a contagem salva neste navegador: " + e.message, true);
    }
  }

  const esc = s => String(s == null ? "" : s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const semZeros = s => String(s).replace(/^0+/, "") || "0";

  function avisar(texto, erro) {
    msg.textContent = texto;
    msg.classList.toggle("erro", !!erro);
  }

  const chaveFat = f => String(f.id);
  const faltantes = f => [...f.ctes].filter(n => !f.separados.has(n)).sort((a, b) => Number(a) - Number(b));
  const feitos = f => [...f.ctes].filter(n => f.separados.has(n)).length;

  function renderFaturas() {
    lista.innerHTML = faturas.map((f, i) => {
      const falta = f.ctes.size - feitos(f);
      return '<span class="sf-chip" style="background:' + f.cor + '">Fatura <b>' + esc(f.fatura) + '</b> · ' +
        feitos(f) + ' de ' + f.ctes.size + ' <span class="sf-falta">' + (falta ? "faltam " + falta : "completa ✔") +
        '</span><button type="button" data-i="' + i + '" title="Finalizar: a fatura sai da tela de todos">Finalizar</button></span>';
    }).join("");
    renderFaltam();
  }

  function linhaFalta(f, n) {
    const d = f.det[n] || {};
    const emissao = String(d.emissao || "").replace(/^(\d{4})-(\d{2})-(\d{2})$/, "$3/$2/$1");
    return "<tr><td class=\"num\">" + esc(d.cte_fmt || n.padStart(6, "0")) + "</td><td class=\"num\">" + esc(d.cte_parceiro || "") +
      "</td><td>" + esc(d.notas_fiscais || "") + "</td><td>" + esc(d.destinatario || "") + "</td><td>" +
      esc([d.cidade_dest, d.uf_dest].filter(Boolean).join("/")) + "</td><td class=\"num\">" + esc(emissao) + "</td></tr>";
  }

  function renderFaltam() {
    faltamSec.hidden = !faturas.length;
    faltamDiv.innerHTML = faturas.map((f, i) => {
      const falta = faltantes(f);
      const pct = f.ctes.size ? Math.round(100 * feitos(f) / f.ctes.size) : 0;
      let corpo;
      if (!falta.length) corpo = '<div class="sf-completa">Todos os ' + f.ctes.size + " CT-e desta fatura foram bipados.</div>";
      else corpo = '<div class="table-scroll"><table class="detail"><thead><tr><th>CT-e nosso</th><th>CT-e parceiro</th>' +
        "<th>NF</th><th>Destinatário</th><th>Cidade</th><th>Emissão</th></tr></thead><tbody>" +
        falta.map(n => linhaFalta(f, n)).join("") + "</tbody></table></div>";
      return '<details class="sf-fatura-falta" data-k="' + esc(chaveFat(f)) + '"' + (abertas.has(chaveFat(f)) ? " open" : "") + ">" +
        '<summary><span class="sf-bola" style="background:' + f.cor + '"></span><b>Fatura ' + esc(f.fatura) + "</b>" +
        '<span class="sf-conta">' + (falta.length ? "faltam <b>" + falta.length + "</b> de " + f.ctes.size : "completa ✔") + "</span>" +
        '<span class="sf-barra"><span style="width:' + pct + "%;background:" + f.cor + '"></span></span>' +
        (f.criado_por ? '<span class="sf-conta">aberta por ' + esc(f.criado_por) + (f.criado_em ? " em " + esc(f.criado_em) : "") + "</span>" : "") +
        (falta.length ? '<button type="button" class="btn" data-excel="' + i + '">Baixar Excel</button>' +
          '<button type="button" class="btn" data-copiar="' + i + '" style="margin-left:0">Copiar lista</button>' : "") +
        "</summary>" + corpo + "</details>";
    }).join("");
  }

  faltamDiv.addEventListener("toggle", e => {
    const d = e.target;
    if (!d.matches || !d.matches("details[data-k]")) return;
    if (d.open) abertas.add(d.dataset.k); else abertas.delete(d.dataset.k);
  }, true);

  // Planilha (.xlsx no padrão Transrota) com os CT-e que faltam -- de uma fatura ou de todas.
  const iso = d => /^\d{4}-\d{2}-\d{2}/.test(String(d || "")) ? String(d).slice(0, 10) : "";
  function baixarFaltantes(lista) {
    const linhas = [];
    for (const f of lista) {
      for (const n of faltantes(f)) {
        const d = f.det[n] || {};
        linhas.push([f.fatura, d.cte_fmt || n.padStart(6, "0"), d.cte_parceiro || "", d.notas_fiscais || "",
          d.destinatario || "", d.cidade_dest || "", d.uf_dest || "", iso(d.emissao)]);
      }
    }
    if (!linhas.length) { avisar("Não falta nenhum CT-e."); return; }
    const hoje = new Date().toLocaleDateString("pt-BR").replace(/\//g, "-");
    const nomes = lista.map(f => f.fatura).join("_");
    const colunas = ["Fatura", "CT-e nosso", "CT-e parceiro", "NF", "Destinatário", "Cidade", "UF", "Emissão"];
    baixarPlanilha({
      nome: "faltantes_fatura_" + nomes + "_" + hoje,
      titulo: "CT-e faltando separar",
      subtitulo: "Fatura" + (lista.length > 1 ? "s " : " ") + lista.map(f => f.fatura).join(", "),
      aba: "Faltantes",
      info: [["Faltam:", linhas.length + " de " + lista.reduce((t, f) => t + f.ctes.size, 0) + " CT-e"]],
      colunas: [
        { t: "Fatura", w: 10, tipo: "centro" }, { t: "CT-e nosso", w: 12, tipo: "centro" }, { t: "CT-e parceiro", w: 14, tipo: "centro" },
        { t: "NF", w: 22 }, { t: "Destinatário", w: 40 }, { t: "Cidade", w: 22 }, { t: "UF", w: 6, tipo: "centro" },
        { t: "Emissão", w: 12, tipo: "data" },
      ],
      linhas,
    }, () => {
      // Sem o servidor: CSV que o Excel abre.
      const csv = [colunas.join(";")].concat(linhas.map(l => l.map((v, i) =>
        '"' + String(i === 7 ? String(v).replace(/^(\d{4})-(\d{2})-(\d{2})$/, "$3/$2/$1") : v).replace(/"/g, '""') + '"').join(";"))).join("\r\n");
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob(["\ufeff" + csv], { type: "text/csv;charset=utf-8" }));
      a.download = "faltantes_fatura_" + nomes + "_" + hoje + ".csv";
      document.body.appendChild(a); a.click(); a.remove();
    });
  }

  document.getElementById("sf-excel-todas").addEventListener("click", () => { baixarFaltantes(faturas); entrada.focus(); });

  faltamDiv.addEventListener("click", async e => {
    const bx = e.target.closest("button[data-excel]");
    if (bx) {
      e.preventDefault();
      baixarFaltantes([faturas[Number(bx.dataset.excel)]]);
      entrada.focus();
      return;
    }
    const b = e.target.closest("button[data-copiar]");
    if (!b) return;
    e.preventDefault();
    const f = faturas[Number(b.dataset.copiar)];
    const linhas = [["Fatura", "CT-e nosso", "CT-e parceiro", "NF", "Destinatário", "Cidade/UF", "Emissão"].join("\t")];
    for (const n of faltantes(f)) {
      const d = f.det[n] || {};
      linhas.push([f.fatura, d.cte_fmt || n.padStart(6, "0"), d.cte_parceiro || "", d.notas_fiscais || "", d.destinatario || "",
        [d.cidade_dest, d.uf_dest].filter(Boolean).join("/"),
        String(d.emissao || "").replace(/^(\d{4})-(\d{2})-(\d{2})$/, "$3/$2/$1")].join("\t"));
    }
    const texto = linhas.join("\n");
    let ok = false;
    try { await navigator.clipboard.writeText(texto); ok = true; } catch (err) { /* tenta o jeito antigo */ }
    if (!ok) {
      const ta = document.createElement("textarea");
      ta.value = texto; ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.select();
      try { ok = document.execCommand("copy"); } catch (err) { ok = false; }
      ta.remove();
    }
    b.textContent = ok ? "Copiado ✔ (cole no Excel)" : "Não consegui copiar";
    setTimeout(() => { b.textContent = "Copiar lista"; }, 2500);
    entrada.focus();
  });

  async function carregarDetalhes(f) {
    try {
      const resp = await fetch("/api/separar-faturas/detalhes", {
        method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cnpj_filial: f.cnpj_filial, ctes: [...f.ctes] }),
      });
      if (!resp.ok) return;
      const r = await resp.json();
      f.det = r.detalhes || {};
      if (faturas.includes(f)) renderFaltam();
    } catch (e) { /* a lista sai só com o nº do CT-e */ }
  }

  lista.addEventListener("click", e => {
    const b = e.target.closest("button[data-i]");
    if (!b) return;
    const f = faturas[Number(b.dataset.i)];
    const falta = f.ctes.size - feitos(f);
    const pergunta = (falta
      ? "Ainda faltam " + falta + " CT-e na fatura " + f.fatura + ".\nFinalizar mesmo assim?"
      : "Finalizar a fatura " + f.fatura + "?") + "\nEla sai da tela de todos que estão separando.";
    if (!confirm(pergunta)) { entrada.focus(); return; }
    b.disabled = true;
    postJson("/api/separar-faturas/finalizar", { fatura_id: f.id })
      .then(() => { avisar("Fatura " + f.fatura + " finalizada."); return atualizar(false); })
      .catch(err => { avisar("Não consegui finalizar: " + err.message, true); b.disabled = false; })
      .finally(() => entrada.focus());
  });

  fArquivos.addEventListener("change", async () => {
    const arquivos = Array.from(fArquivos.files || []);
    fArquivos.value = "";
    const erros = [];
    for (const arq of arquivos) {
      avisar("Lendo " + arq.name + "…");
      try {
        const dados = new FormData();
        dados.append("arquivo", arq);
        // Carregar de novo uma fatura já aberta só atualiza a lista de CT-e (os bips continuam).
        await api("/api/separar-faturas/fatura", { method: "POST", body: dados });
      } catch (e) {
        erros.push(arq.name + ": " + e.message);
      }
    }
    await atualizar(true);
    if (erros.length) avisar(erros.join(" | "), true);
    else avisar(faturas.length ? "Pronto. Pode bipar." : "Pode escolher vários PDFs de uma vez.");
    entrada.focus();
  });

  // Faturas em que o CT-e nosso (filial + número) entrou.
  function faturasDoCte(cnpjFilial, numero) {
    const n = semZeros(numero);
    return faturas.filter(f => f.ctes.has(n) && (!f.cnpj_filial || !cnpjFilial || f.cnpj_filial === cnpjFilial));
  }

  let audio;
  function tocar(notas) {
    try {
      audio = audio || new (window.AudioContext || window.webkitAudioContext)();
      let t = audio.currentTime;
      for (const [freq, dur] of notas) {
        const o = audio.createOscillator(), g = audio.createGain();
        o.frequency.value = freq; o.type = "square"; g.gain.value = 0.08;
        o.connect(g); g.connect(audio.destination); o.start(t); o.stop(t + dur); t += dur + 0.04;
      }
    } catch (e) { /* sem som */ }
  }
  const NOTAS = [880, 1320, 660, 1047, 784, 1175, 587, 988];

  function mostrar(cor, html) {
    painel.className = "sf-painel" + (cor ? " cheio" : "");
    painel.style.background = cor || "";
    painel.innerHTML = html;
  }

  const VIA = { nosso: "CT-e nosso", parceiro: "DACTE do parceiro", nf: "pela NF", digitado: "nº do CT-e nosso" };

  function linhaDetalhe(c, fats) {
    const partes = [
      (fats.length ? "Fatura <b>" + fats.map(f => esc(f.fatura)).join(" + ") + "</b> · " : "") +
        "CT-e nosso <b>" + esc(c.cte_fmt || c.cte) + "</b>" +
        (c.cte_parceiro ? " · parceiro <b>" + esc(c.cte_parceiro) + "</b>" : "") +
        (c.notas_fiscais ? " · NF " + esc(c.notas_fiscais) : ""),
    ];
    const dest = [c.destinatario, [c.cidade_dest, c.uf_dest].filter(Boolean).join("/")].filter(Boolean).join(" — ");
    const emissao = String(c.emissao || "").replace(/^(\d{4})-(\d{2})-(\d{2})$/, "$3/$2/$1");
    if (dest || emissao) partes.push(esc(dest) + (emissao ? " · emissão " + esc(emissao) : ""));
    if (c.via && VIA[c.via]) partes.push('<span style="opacity:.8">achado ' + (c.via === "nf" ? "pela NF" : "pelo " + VIA[c.via]) + "</span>");
    return partes.join("<br>");
  }

  async function processar(leitura) {
    if (!faturas.length) {
      mostrar(null, '<div class="sf-rotulo">Carregue as faturas primeiro</div>');
      return;
    }
    mostrar(null, '<div class="sf-rotulo">Consultando…</div>');
    let r;
    try {
      const resp = await fetch("/api/separar-faturas/consultar", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          leitura: leitura,
          clientes: [...new Set(faturas.map(f => f.cnpj_cliente).filter(Boolean))],
          filiais: [...new Set(faturas.map(f => f.cnpj_filial).filter(Boolean))],
        }),
      });
      if (resp.status === 401) throw new Error("sessão expirada -- entre de novo no painel");
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      r = await resp.json();
    } catch (e) {
      tocar([[220, .18], [180, .25]]);
      mostrar(COR_NADA, '<div class="sf-rotulo">Falha na consulta</div><div class="sf-det">' + esc(e.message) + ". Bipe de novo.</div>");
      return;
    }
    if (!r.ok) {
      tocar([[220, .18], [180, .25]]);
      mostrar(COR_NADA, '<div class="sf-rotulo">Leitura não reconhecida</div><div class="sf-det">' + esc(r.erro) + "</div>");
      return;
    }

    const candidatos = r.ctes.slice();
    const tem = (filial, numero) => candidatos.some(c => c.cnpj_filial === filial && semZeros(c.cte) === semZeros(numero));
    // Chave do nosso CT-e que ainda não está na base: a filial e o número saem da chave.
    if (r.modelo === "57" && faturas.some(f => f.cnpj_filial === r.cnpj_emitente) && !tem(r.cnpj_emitente, r.numero))
      candidatos.unshift({ via: "nosso", cnpj_filial: r.cnpj_emitente, cte: r.numero });
    // Número digitado: pode ser o do nosso CT-e, conferido direto nas faturas.
    if (r.digitado) {
      for (const f of faturas) {
        if (f.ctes.has(r.digitado) && !tem(f.cnpj_filial, r.digitado))
          candidatos.unshift({ via: "digitado", cnpj_filial: f.cnpj_filial, cte: r.digitado });
      }
    }

    const comFatura = candidatos.map(c => ({ c, fats: faturasDoCte(c.cnpj_filial, c.cte) }));
    const dentro = comFatura.filter(x => x.fats.length);
    const nas = [...new Set(dentro.flatMap(x => x.fats))];

    if (!nas.length) {
      tocar([[220, .18], [180, .25]]);
      let det;
      if (comFatura.length) {
        det = "Não está nas faturas carregadas.<hr>" + comFatura.slice(0, 4).map(x => linhaDetalhe(x.c, [])).join("<hr>");
      } else if (r.digitado) {
        det = "Nenhum CT-e nosso, CT-e do parceiro ou NF com o nº <b>" + esc(r.digitado) + "</b> nas faturas ou na base.";
      } else {
        det = esc(r.cnpj_emitente_fmt ? "Emitente " + r.cnpj_emitente_fmt + " · nº " + r.numero + " — " : "") +
          "não achei CT-e nosso ligado a esse documento na base sincronizada.";
      }
      // Está numa fatura da separação que não está na tela: finalizada, ou aberta
      // por outra pessoa agora há pouco.
      const naTela = new Set(faturas.map(f => f.id));
      const outras = (r.na_separacao || []).filter(x => !naTela.has(x.id));
      if (outras.length) {
        const abertas = outras.filter(x => x.aberta);
        const linhas = outras.map(x => "Fatura <b>" + esc(x.fatura) + "</b> — " + (x.aberta
          ? "aberta (a tela vai atualizar; bipe de novo)"
          : "finalizada" + (x.finalizada_em ? " em " + esc(x.finalizada_em) : "") + (x.finalizada_por ? " por " + esc(x.finalizada_por) : "") +
            ". Para continuar separando, carregue o PDF dela de novo (volta com os bips que já tinha)."));
        mostrar(COR_NADA, '<div class="sf-rotulo">Está numa fatura que não está carregada</div><div class="sf-numero varias">' +
          outras.map(x => esc(x.fatura)).join(" + ") + '</div><div class="sf-det">' + linhas.join("<br>") +
          (comFatura.length ? "<hr>" + comFatura.slice(0, 4).map(x => linhaDetalhe(x.c, [])).join("<hr>") : "") + "</div>");
        if (abertas.length) atualizar(true);
        return;
      }
      mostrar(COR_NADA, '<div class="sf-rotulo">Não encontrado</div><div class="sf-numero varias">—</div><div class="sf-det">' + det + "</div>");
      return;
    }

    // Marca como separado em cada fatura, no banco (lá se vê se alguém já tinha bipado).
    const marcas = [];
    for (const x of dentro) {
      const n = semZeros(x.c.cte);
      for (const f of x.fats) {
        marcas.push({ fatura_id: f.id, cte: n });
        if (!f.det[n] && x.c.cte_fmt) f.det[n] = x.c;
      }
    }
    let avisoSalvo = "";
    let repetido = false;
    try {
      const resp = await postJson("/api/separar-faturas/marcar", { marcas, leitura });
      const ok = (resp.marcas || []).filter(m => !m.erro);
      for (const m of ok) {
        const f = faturas.find(ff => ff.id === m.fatura_id);
        if (f) f.separados.add(m.cte);
      }
      const antes = ok.filter(m => !m.novo);
      repetido = ok.length > 0 && antes.length === ok.length;
      if (repetido) {
        const quem = [...new Set(antes.map(m => [m.bipado_por, m.bipado_em].filter(Boolean).join(" em ")))].filter(Boolean);
        avisoSalvo = '<div class="sf-aviso">Já tinha sido bipado' + (quem.length ? " (" + esc(quem.join("; ")) + ")" : "") + "</div>";
      }
      if ((resp.marcas || []).some(m => m.erro)) {
        avisoSalvo += '<div class="sf-aviso">Fatura já finalizada por outra pessoa — para continuar, carregue o PDF dela de novo</div>';
        atualizar(false);
      }
      avisoSalvo += situacaoProtocolo(ok.map(m => m.protocolo).filter(Boolean));
    } catch (e) {
      avisoSalvo = '<div class="sf-aviso">NÃO SALVOU (' + esc(e.message) + ") — bipe de novo</div>";
    }
    renderFaturas();
    const restam = nas.map(f => (nas.length > 1 ? "fatura " + esc(f.fatura) + ": " : "") +
      (f.ctes.size - feitos(f) ? "faltam " + (f.ctes.size - feitos(f)) : "completa ✔")).join(" · ");

    const det = dentro.map(x => linhaDetalhe(x.c, x.fats)).join("<hr>");
    let html;
    if (nas.length === 1) {
      const f = nas[0];
      tocar([[NOTAS[faturas.indexOf(f) % NOTAS.length], .12]]);
      html = '<div class="sf-rotulo">Fatura</div><div class="sf-numero">' + esc(f.fatura) + '</div><div class="sf-det">' + det + "</div>";
      if (dentro.length > 1) html += '<div class="sf-aviso">' + dentro.length + " CT-e nossos neste conhecimento</div>";
      html += avisoSalvo + '<div class="sf-det">' + restam + "</div>";
      mostrar(f.cor, html);
    } else {
      tocar([[700, .1], [500, .2]]);
      html = '<div class="sf-rotulo">Em mais de uma fatura</div><div class="sf-numero varias">' +
        nas.map(f => esc(f.fatura)).join(" + ") + '</div><div class="sf-det">' + det + "</div>" +
        '<div class="sf-aviso">Mesmo conhecimento em ' + nas.length + " faturas — tirar cópia</div>" +
        avisoSalvo + '<div class="sf-det">' + restam + "</div>";
      mostrar(COR_VARIAS, html);
    }
    const foraDelas = comFatura.length - dentro.length;
    if (foraDelas > 0 && r.digitado)
      painel.insertAdjacentHTML("beforeend", '<div class="sf-aviso">O nº também bate com ' + foraDelas + " documento(s) fora das faturas</div>");
  }

  // Como o bip ficou na Emissão de Protocolo (o mesmo CT-e pode vir 2x, um por fatura).
  function situacaoProtocolo(lista) {
    if (!lista.length) return "";
    const protocolos = [...new Set(lista.map(p => p.protocolo_id).filter(Boolean))];
    if (protocolos.length)
      return '<div class="sf-det">Já está no protocolo nº ' + protocolos.map(esc).join(", ") + " da Emissão de Protocolo</div>";
    if (lista.every(p => p.bip === "fora"))
      return '<div class="sf-aviso">Não foi para a Emissão de Protocolo: CT-e fora das suas empresas (ou ainda fora da base)</div>';
    if (lista.some(p => p.bip === "novo")) return '<div class="sf-det">✔ Bipado também na Emissão de Protocolo</div>';
    return '<div class="sf-det">Já estava bipado na Emissão de Protocolo</div>';
  }

  entrada.addEventListener("keydown", e => {
    if (e.key !== "Enter") return;
    e.preventDefault();
    const leitura = entrada.value.trim();
    entrada.value = "";
    if (leitura) processar(leitura);
  });

  // Bips de outras pessoas e faturas finalizadas por elas aparecem sozinhos.
  setInterval(() => { if (!document.hidden) atualizar(false); }, ATUALIZAR_SEG * 1000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) atualizar(false); });

  (async () => {
    avisar("Buscando faturas abertas…");
    await importarAntigas();
    if (await atualizar(true)) {
      avisar(faturas.length
        ? "Faturas abertas: " + faturas.map(f => f.fatura).join(", ") + ". Pode bipar."
        : "Pode escolher vários PDFs de uma vez.");
    }
    // CT-e separados antes de este bip valer na Emissão de Protocolo: grava lá agora.
    if (faturas.some(f => f.separados.size)) {
      try {
        const r = await postJson("/api/separar-faturas/sincronizar-bipagem", {});
        if (r.gravados) avisar(r.gravados + " CT-e já separados foram bipados também na Emissão de Protocolo.");
      } catch (e) { /* tenta de novo na próxima abertura */ }
    }
  })();
  entrada.focus();
})();
