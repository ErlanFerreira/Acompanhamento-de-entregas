# Um banco (projeto Neon) por função

Cada projeto gratuito da Neon tem a própria cota de 5 GB/mês de transferência. Com um
banco por função, o que uma tela lê não gasta a cota das outras, e uma função continua
funcionando se outro banco estourar.

Todos os bancos novos são **opcionais**: sem a variável, a tabela fica onde estava antes.
Dá para ligar um de cada vez, sem pressa.

## Mapa

Nome sugerido do projeto na Neon (Project settings > General > Name), variável (Vercel e
GitHub Secrets) e o que cada um guarda:

| Projeto Neon | Variável | Tabelas | Se não houver a variável |
|---|---|---|---|
| `sac-cargas` (o principal) | `DATABASE_URL` | `cargas`, `meta`, `emails_processados` | (obrigatório) |
| `sac-painel` | `PAINEL_DATABASE_URL` | `painel_snapshots` | principal |
| `sac-historico` | `HISTORICO_DATABASE_URL` | `historico_dia`, `historico_tomador` | principal |
| `sac-comprovantes` | `COMPROVANTES_DATABASE_URL` | `bipagens`, `tratativas_comprovante` | bips: `BIP_DATABASE_URL` ou principal; tratativas: `sac-consultas` |
| `sac-protocolos` | `PROTOCOLOS_DATABASE_URL` | `protocolos_fatura` (com o arquivo) | `BIP_DATABASE_URL` ou principal |
| `sac-usuarios` | `USUARIOS_DATABASE_URL` | `usuarios`, `tentativas_login` | `sac-consultas` |
| `sac-agendamento` | `AGENDAMENTO_DATABASE_URL` | `agendamentos_entrega` | `sac-consultas` |
| `sac-emissao` | `EMISSAO_DATABASE_URL` | `emissoes_cte`, `emissao_robos`, `emissao_leituras` | `sac-consultas` |
| `sac-gdc` | `GDC_DATABASE_URL` | `gdc_entregas`, `gdc_notas` | principal |
| `sac-consultas` | `CONSULTAS_DATABASE_URL` | `consulta_jobs`, `consulta_itens` | principal |

`BIP_DATABASE_URL` é o nome antigo (bips e protocolos juntos) e continua valendo. Quando os
dois bancos novos existirem, apague-a.

Onde cada variável precisa estar:
- **Vercel** (Environment Variables, *Production*): todas. Depois, Redeploy.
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
   O secret `ANTIGO_DATABASE_URL` deve ser a connection string do banco de onde saem os dados.
   Pode rodar de novo sem duplicar nada. Marque *simular* antes, se quiser só contar.
4. **Vercel**: crie a mesma variável e faça **Redeploy**.
5. Confira na tela **Uso do banco** (supervisor): o consumo aparece na coluna do banco novo.

| Banco novo | De onde copiar (`ANTIGO_DATABASE_URL`) | Campo `tabelas` |
|---|---|---|
| painel | nada (a sincronização regrava) | — |
| historico | principal | `historico_dia,historico_tomador` |
| comprovantes | principal (ou o projeto dos bips, se já existir) | `bipagens` |
| comprovantes | `sac-consultas` (de onde as tratativas saem) | `tratativas_comprovante` |
| protocolos | principal (ou o projeto dos bips) | `protocolos_fatura` |
| usuarios | `sac-consultas` | `usuarios` |
| agendamento | `sac-consultas` | `agendamentos_entrega` |

Os comprovantes pedem duas execuções (uma por origem). Sempre com `tabelas` preenchido: sem
ele, o script recopiaria tabelas que já saíram daquele banco antes.

## Cuidados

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
- **Limite de projetos**: o plano gratuito tem um número máximo de projetos. Apague os que
  ficarem sem uso (o principal antigo `acompanhamento`, os `bips` e `painel` antigos) só depois
  de conferir que nada neles é lido.
- **Tabelas velhas**: depois de ligar um banco, as tabelas que ficaram para trás no banco de
  origem não são mais lidas. Podem ser apagadas depois de alguns dias, quando tudo estiver
  conferido (nada a fazer com pressa).
