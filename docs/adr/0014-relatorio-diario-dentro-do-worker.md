---
status: accepted
type: software
---

# 14. Relatório diário dentro do worker, sem banco nem cron do Railway

## Context

Quem opera o robô, às vezes para outras pessoas, quer receber por email um PDF com as vagas enviadas e as falhas de
cada dia (BR-023). Os números existem só dentro do processo: o envio na memória do worker e as falhas no log.

## Decision

Uma tarefa async do próprio worker, ligada só com `ADMIN_EMAIL_TO`, confere a cada minuto se o dia de Brasília virou e
manda o PDF pelo Resend. O `Dispatcher` conta as vagas aceitas, e um handler de log conta cada aviso e erro. Com
`STATE_FILE`, a contagem fica num arquivo próprio (`daily-report.json`), ao lado dele.

## Alternatives

- **Cron do Railway:** é outro serviço, que sobe, roda e termina ([Cron Jobs](https://docs.railway.com/cron-jobs)). Ele
  não enxerga a memória do worker, então precisaria de um banco ou da API de logs. O horário é em UTC.
- **Ler os logs do Railway (API ou MCP):** pede um token do Railway guardado no worker, com acesso ao projeto, e
  procura num texto o que o processo já sabe. O MCP serve a um agente, não a um worker.
- **Banco de dados:** um serviço a mais para guardar uns poucos números por dia.

## Trade-offs

- **We gain:** nenhum serviço, token ou dependência a mais; uma falha nova no código já entra no relatório sem mudar
  nada; sem a variável, nada roda.
- **We pay:** com o worker fora do ar, o relatório atrasa até ele voltar; sem `STATE_FILE`, um deploy recomeça a
  contagem; uma queda brusca perde até 1 minuto. O exemplo da falha sai em inglês, como está no log.
- **The rejected option would cost:** mais um serviço para manter e pagar, ou um token do Railway exposto ao worker.

## Consequences

- O arquivo é separado do de vagas vistas (ADR 0004): um problema na contagem não faz vaga ser reenviada.
- Ele guarda título, empresa, nota e motivo das vagas enviadas, o que o ADR 0004 não permite no de vistas: a lista do
  relatório precisa deles. O dia é apagado depois do envio, ou após 7 dias sem conseguir enviar.
- O motivo da nota fala do currículo de quem recebe as vagas; quem opera o robô para outra pessoa passa a ver isso.
- Todo aviso e erro novo do log aparece num email: ele não pode levar segredo nem dado pessoal (`AGENTS.md`,
  princípio 4). O contador ainda passa o texto por `redact()`.
- O PDF não tem hora de geração: o mesmo dia dá os mesmos bytes, e o Resend descarta a repetição.
- Rever se for preciso histórico entre dias, painel ou um relatório só para vários workers.
