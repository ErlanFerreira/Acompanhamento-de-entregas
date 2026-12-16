# Um banco (projeto Neon) por função

Cada projeto gratuito da Neon tem a própria cota de 5 GB/mês de transferência. Com um
banco por função, o que uma tela lê não gasta a cota das outras, e uma função continua
funcionando se outro banco estourar.

**Estado em 01/12/2026: todos os bancos abaixo estão ligados e com os dados** (variável na
Vercel e no GitHub + Redeploy): `sac-painel`, `sac-historico`, `sac-comprovantes`,
`sac-protocolos`, `sac-usuarios` e `sac-agendamento` entraram em 01/12; `sac-emissao`,
`sac-gdc` e `sac-consultas` já estavam.

Cada variável é **opcional** no código: sem ela a tabela fica onde estava antes (coluna "Se
não houver a variável"), então dá para ligar ou desligar um banco de cada vez.

## Mapa (projetos Neon, todos na região AWS São Paulo)

Nome do projeto na Neon (Project settings > General > Name), variável (Vercel, GitHub
Secrets e `.env`) e o que cada um guarda:

| Projeto Neon | Variável | Tabelas | Se não houver a variável |
|---|---|---|---|
| `sac-cargas` (o principal) | `DATABASE_URL` | `cargas`, `meta`, `emails_processados` | (obrigatório) |
| `sac-painel` | `PAINEL_DATABASE_URL` | `painel_snapshots` | principal |
| `sac-historico` | `HISTORICO_DATABASE_URL` | `historico_dia`, `historico_tomador` | principal |
| `sac-comprovantes` | `COMPROVANTES_DATABASE_URL` | `bipagens`, `tratativas_comprovante` | bips: `BIP_DATABASE_URL` ou principal; tratativas: `sac-consultas` |
| `sac-protocolos` | `PROTOCOLOS_DATABASE_URL` | `protocolos_fatura` (com o arquivo), `separacao_faturas` e `separacao_ctes` (tela Separar CTE / Fatura) | `BIP_DATABASE_URL` ou principal |
| `sac-usuarios` | `USUARIOS_DATABASE_URL` | `usuarios`, `tentativas_login` | `sac-consultas` |
| `sac-agendamento` | `AGENDAMENTO_DATABASE_URL` | `agendamentos_entrega` | `sac-consultas` |
| `sac-emissao` | `EMISSAO_DATABASE_URL` | `emissoes_cte`, `emissao_robos`, `emissao_leituras` | `sac-consultas` |
| `sac-gdc` | `GDC_DATABASE_URL` | `gdc_entregas`, `gdc_notas` | principal |
| `sac-consultas` | `CONSULTAS_DATABASE_URL` | `consulta_jobs`, `consulta_itens` | principal |

`BIP_DATABASE_URL` é o nome antigo (bips e protocolos juntos) e continua valendo no código,
mas **não existe mais na Vercel**: foi substituída por `COMPROVANTES_` e `PROTOCOLOS_`.

### Projetos antigos (sem uso)

Ficaram na Neon depois da troca e **não são lidos pelo sistema**. Podem ser apagados quando
tudo estiver conferido por alguns dias:

- `acompanhamento` e `Acompanhamento Atrasos`: bancos principais anteriores.
- `sac-painel-ohio-antigo`: o primeiro `sac-painel`, criado por engano na região Ohio (a
  região padrão do formulário de criar projeto da Neon é Ohio; **troque para São Paulo**).

Os projetos `gestao-escolar` e `destaque-setor` são de outros sistemas.

Onde cada variável precisa estar:
- **Vercel** (Environment Variables, *Production*): todas. Depois, Redeploy (a Vercel pede o
  código do autenticador para confirmar).
- **GitHub** (Settings > Secrets and variables > Actions > *Secrets*): todas as que os
  workflows leem. O workflow sync lê `PAINEL_` e `HISTORICO_`; resumo diário lê `USUARIOS_`;
  consulta lê `CONSULTAS_`; emissão lê `EMISSAO_`; "Migrar do banco antigo" lê todas.
- **`.env` do PC**: o robô de emissão usa `EMISSAO_DATABASE_URL`;
  `scripts/importar_xml_agendamento.py` usa `AGENDAMENTO_DATABASE_URL` e `DATABASE_URL`.

Nunca cole a connection string em chat nem em arquivo do repositório.

## Passo a passo para ligar um banco

1. **Neon**: crie o projeto (região *AWS São Paulo*) com o nome da tabela acima e copie a
   connection string (a com `-pooler` no host).
2. **GitHub**: crie o secret `<VARIÁVEL>` com essa string. Ainda **não** configure a Vercel.
3. **Copiar os dados** (pule se a coluna "de onde copiar" disser "nada"):
   Actions > **Migrar do banco antigo** > *Run workflow*, com o campo `tabelas` preenchido.
   O secret `ANTIGO_DATABASE_URL` deve ser a connection string do banco de onde saem os dados
   **daquela rodada** (troque o secret entre uma rodada e outra, se a origem mudar).
   Pode rodar de novo sem duplicar nada. Marque *simular* antes, se quiser só contar. O
   resultado aparece no log da etapa "Run python scripts/migrar_banco_antigo.py" (uma linha
   por tabela: "N no banco antigo, M copiados").
4. **Vercel**: crie a mesma variável e faça **Redeploy**.
5. Confira na tela **Uso do banco** (supervisor): o consumo aparece na coluna do banco novo.

| Banco novo | De onde copiar (`ANTIGO_DATABASE_URL`) | Campo `tabelas` |
|---|---|---|
| painel | nada (a sincronização regrava) | — |
| historico | principal (`sac-cargas`) | `historico_dia,historico_tomador` |
| comprovantes | principal (`sac-cargas`) | `bipagens` |
| comprovantes | `sac-consultas` (de onde as tratativas saem) | `tratativas_comprovante` |
| protocolos | principal (`sac-cargas`) | `protocolos_fatura` |
| usuarios | `sac-consultas` | `usuarios` |
| agendamento | `sac-consultas` | `agendamentos_entrega` |

Os comprovantes pedem duas execuções (uma por origem). Sempre com `tabelas` preenchido: sem
ele, o script recopiaria tabelas que já saíram daquele banco antes.

### Como foi ligado em 01/12/2026

Copiados, nesta ordem: `usuarios` (8) e `agendamentos_entrega` (52) a partir do
`sac-consultas`; `tratativas_comprovante` (0, não havia); `bipagens` (4.829) e
`protocolos_fatura` (92) a partir do `sac-cargas`. Rodou-se a cópia de bips e protocolos uma
segunda vez logo antes do Redeploy (nada novo a copiar), o sync gravou o Painel pronto no
`sac-painel` novo e a Vercel foi redeployada com as cinco variáveis novas (`PAINEL_`,
`USUARIOS_`, `AGENDAMENTO_`, `COMPROVANTES_` e `PROTOCOLOS_DATABASE_URL`).

Na mesma noite entrou o histórico: `historico_dia` (35) e `historico_tomador` (61.881) copiados
do `sac-cargas`, `HISTORICO_DATABASE_URL` na Vercel e novo Redeploy. Conferido em produção: a
tela de Histórico respondeu com a série completa (de 01/11 a 01/12) e o `/uso-banco` passou a
mostrar a coluna "Histórico" com as leituras de `api_historico`, sem leitura nova no principal.

## Cuidados

- **A cópia precisa do banco principal no ar.** O script abre o principal (cria tabelas e
  faz a semente) mesmo quando as tabelas copiadas moram em outro banco. Com o `sac-cargas`
  sem cota, a cópia falha logo no início ("exceeded the quota"), sem gravar nada.
- **Não suba código para o `main` com a cópia pela metade.** Cada push gera um deploy na
  Vercel, e o deploy lê as variáveis que já existirem: se `USUARIOS_DATABASE_URL` estiver lá
  e a tabela ainda não tiver sido copiada, ninguém consegue entrar.
- **Protocolos**: não gere protocolo entre a cópia e o Redeploy. O número segue de onde o banco
  de origem parou.
- **Login**: copie `usuarios` **antes** de configurar `USUARIOS_DATABASE_URL`, ou ninguém entra.
  Os ids são mantidos, então os cookies de sessão continuam valendo. O bloqueio por senha errada
  (`tentativas_login`) não é copiado.
- **Protocolo e bips em bancos diferentes**: ao gerar um protocolo, o app grava o protocolo num
  banco e marca os bips no outro. Se a segunda gravação falhar, fica um protocolo sem bips
  (raro; basta cancelá-lo na tela).
- **Primeiro acesso depois de ficar parado**: cada projeto Neon suspende sozinho após ~5 min e
  leva cerca de 1 s para acordar. Uma tela que usa vários bancos pode demorar um pouco mais na
  primeira abertura. O workflow keepalive (se estiver ativo) ameniza.
- **Limite de projetos**: a Neon aceitou 15 projetos na organização gratuita (não há o limite de
  10 que se esperava). Apague os que ficarem sem uso, só depois de conferir que nada neles é
  lido (ver "Projetos antigos").
- **Tabelas velhas**: depois de ligar um banco, as tabelas que ficaram para trás no banco de
  origem (`usuarios`, `bipagens`, `protocolos_fatura`, `agendamentos_entrega`...) não são mais
  lidas. Podem ser apagadas depois de alguns dias, quando tudo estiver conferido (nada a fazer
  com pressa).

## Onde olhar o consumo

A tela **Uso do banco** (`/uso-banco`, só supervisor) mostra, por dia e por banco, quanto cada
tela e cada robô leu. O maior leitor do principal era a lista de faturas pendentes (uma consulta
por bip pendente); hoje ela busca os CT-e em lote. A lista de protocolos do analista com escopo
de empresa lê só os protocolos que mostra.
