// Separar CTE / Fatura: carrega os PDFs das faturas (lidos no servidor, sem
// gravar) e, a cada bip, mostra em qual fatura o conhecimento entrou.
// As faturas e os CT-e já bipados ficam salvos neste navegador (localStorage)
// até a fatura ser finalizada -- nada vai para o banco.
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

  const CHAVE_SALVO = "separarFaturas.v1";

  function salvar() {
    try {
      localStorage.setItem(CHAVE_SALVO, JSON.stringify(faturas.map(f => ({
        fatura: f.fatura, ano: f.ano, cnpj_filial: f.cnpj_filial, cnpj_cliente: f.cnpj_cliente,
        arquivo: f.arquivo, cor: f.cor, ctes: [...f.ctes], separados: [...f.separados],
      }))));
    } catch (e) {
      avisar("Não consegui salvar neste navegador -- se recarregar a página, a contagem se perde.", true);
    }
  }

  function restaurar() {
    let salvas = [];
    try { salvas = JSON.parse(localStorage.getItem(CHAVE_SALVO) || "[]"); } catch (e) { salvas = []; }
    if (!Array.isArray(salvas)) return;
    faturas = salvas.filter(f => f && f.fatura && Array.isArray(f.ctes)).map(f => ({
      ...f, ctes: new Set(f.ctes), separados: new Set(f.separados || []), det: {},
    }));
    faturas.forEach(carregarDetalhes);
  }

  const esc = s => String(s == null ? "" : s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const semZeros = s => String(s).replace(/^0+/, "") || "0";

  function avisar(texto, erro) {
    msg.textContent = texto;
    msg.classList.toggle("erro", !!erro);
  }

  function proximaCor() {
    const usadas = new Set(faturas.map(f => f.cor));
    return CORES.find(c => !usadas.has(c)) || CORES[faturas.length % CORES.length];
  }

  const chaveFat = f => f.cnpj_filial + "|" + f.fatura;
  const faltantes = f => [...f.ctes].filter(n => !f.separados.has(n)).sort((a, b) => Number(a) - Number(b));

  function renderFaturas() {
    lista.innerHTML = faturas.map((f, i) => {
      const falta = f.ctes.size - f.separados.size;
      return '<span class="sf-chip" style="background:' + f.cor + '">Fatura <b>' + esc(f.fatura) + '</b> · ' +
        f.separados.size + ' de ' + f.ctes.size + ' <span class="sf-falta">' + (falta ? "faltam " + falta : "completa ✔") +
        '</span><button type="button" data-i="' + i + '" title="Finalizar: tira a fatura da tela e apaga a contagem salva">Finalizar</button></span>';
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
      const pct = f.ctes.size ? Math.round(100 * f.separados.size / f.ctes.size) : 0;
      let corpo;
      if (!falta.length) corpo = '<div class="sf-completa">Todos os ' + f.ctes.size + " CT-e desta fatura foram bipados.</div>";
      else corpo = '<div class="table-scroll"><table class="detail"><thead><tr><th>CT-e nosso</th><th>CT-e parceiro</th>' +
        "<th>NF</th><th>Destinatário</th><th>Cidade</th><th>Emissão</th></tr></thead><tbody>" +
        falta.map(n => linhaFalta(f, n)).join("") + "</tbody></table></div>";
      return '<details class="sf-fatura-falta" data-k="' + esc(chaveFat(f)) + '"' + (abertas.has(chaveFat(f)) ? " open" : "") + ">" +
        '<summary><span class="sf-bola" style="background:' + f.cor + '"></span><b>Fatura ' + esc(f.fatura) + "</b>" +
        '<span class="sf-conta">' + (falta.length ? "faltam <b>" + falta.length + "</b> de " + f.ctes.size : "completa ✔") + "</span>" +
        '<span class="sf-barra"><span style="width:' + pct + "%;background:" + f.cor + '"></span></span>' +
        (falta.length ? '<button type="button" class="btn" data-copiar="' + i + '">Copiar lista</button>' : "") +
        "</summary>" + corpo + "</details>";
    }).join("");
  }

  faltamDiv.addEventListener("toggle", e => {
    const d = e.target;
    if (!d.matches || !d.matches("details[data-k]")) return;
    if (d.open) abertas.add(d.dataset.k); else abertas.delete(d.dataset.k);
  }, true);

  faltamDiv.addEventListener("click", async e => {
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
    const falta = f.ctes.size - f.separados.size;
    const pergunta = falta
      ? "Ainda faltam " + falta + " CT-e na fatura " + f.fatura + ".\nFinalizar mesmo assim? A contagem dela será apagada."
      : "Finalizar a fatura " + f.fatura + "? Ela sai da tela e a contagem salva é apagada.";
    if (!confirm(pergunta)) { entrada.focus(); return; }
    faturas.splice(faturas.indexOf(f), 1);
    salvar();
    renderFaturas();
    avisar("Fatura " + f.fatura + " finalizada.");
    entrada.focus();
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
        const resp = await fetch("/api/separar-faturas/fatura", { method: "POST", credentials: "same-origin", body: dados });
        if (resp.status === 401) throw new Error("sessão expirada -- entre de novo no painel");
        const r = await resp.json();
        if (!resp.ok) throw new Error(r.erro || "HTTP " + resp.status);
        const ja = faturas.findIndex(f => f.fatura === r.fatura && f.cnpj_filial === r.cnpj_filial);
        const item = {
          ...r, ctes: new Set(r.ctes), cor: ja >= 0 ? faturas[ja].cor : proximaCor(),
          // Carregar a mesma fatura de novo não perde o que já foi bipado.
          separados: new Set(ja >= 0 ? [...faturas[ja].separados].filter(n => r.ctes.includes(n)) : []),
          det: ja >= 0 ? faturas[ja].det : {},
        };
        if (ja >= 0) faturas[ja] = item; else faturas.push(item);
        carregarDetalhes(item);
      } catch (e) {
        erros.push(arq.name + ": " + e.message);
      }
    }
    salvar();
    renderFaturas();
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
      mostrar(COR_NADA, '<div class="sf-rotulo">Não encontrado</div><div class="sf-numero varias">—</div><div class="sf-det">' + det + "</div>");
      return;
    }

    // Marca como separado em cada fatura (antes ver se já tinha sido bipado).
    let novos = 0;
    for (const x of dentro) {
      const n = semZeros(x.c.cte);
      for (const f of x.fats) {
        if (!f.separados.has(n)) { f.separados.add(n); novos++; }
        if (!f.det[n] && x.c.cte_fmt) f.det[n] = x.c;
      }
    }
    if (novos) salvar();
    renderFaturas();
    const repetido = novos === 0;
    const restam = nas.map(f => (nas.length > 1 ? "fatura " + esc(f.fatura) + ": " : "") +
      (f.ctes.size - f.separados.size ? "faltam " + (f.ctes.size - f.separados.size) : "completa ✔")).join(" · ");

    const det = dentro.map(x => linhaDetalhe(x.c, x.fats)).join("<hr>");
    let html;
    if (nas.length === 1) {
      const f = nas[0];
      tocar([[NOTAS[faturas.indexOf(f) % NOTAS.length], .12]]);
      html = '<div class="sf-rotulo">Fatura</div><div class="sf-numero">' + esc(f.fatura) + '</div><div class="sf-det">' + det + "</div>";
      if (dentro.length > 1) html += '<div class="sf-aviso">' + dentro.length + " CT-e nossos neste conhecimento</div>";
      if (repetido) html += '<div class="sf-aviso">Já tinha sido bipado</div>';
      html += '<div class="sf-det">' + restam + "</div>";
      mostrar(f.cor, html);
    } else {
      tocar([[700, .1], [500, .2]]);
      html = '<div class="sf-rotulo">Em mais de uma fatura</div><div class="sf-numero varias">' +
        nas.map(f => esc(f.fatura)).join(" + ") + '</div><div class="sf-det">' + det + "</div>" +
        '<div class="sf-aviso">Mesmo conhecimento em ' + nas.length + " faturas — tirar cópia</div>" +
        (repetido ? '<div class="sf-aviso">Já tinha sido bipado</div>' : "") +
        '<div class="sf-det">' + restam + "</div>";
      mostrar(COR_VARIAS, html);
    }
    const foraDelas = comFatura.length - dentro.length;
    if (foraDelas > 0 && r.digitado)
      painel.insertAdjacentHTML("beforeend", '<div class="sf-aviso">O nº também bate com ' + foraDelas + " documento(s) fora das faturas</div>");
  }

  entrada.addEventListener("keydown", e => {
    if (e.key !== "Enter") return;
    e.preventDefault();
    const leitura = entrada.value.trim();
    entrada.value = "";
    if (leitura) processar(leitura);
  });

  restaurar();
  if (faturas.length) {
    renderFaturas();
    avisar("Faturas em andamento recuperadas (" + faturas.map(f => f.fatura).join(", ") + "). Pode continuar bipando.");
  }
  entrada.focus();
})();
