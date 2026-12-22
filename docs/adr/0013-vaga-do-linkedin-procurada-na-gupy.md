---
status: accepted
type: software
---

# 13. Vaga do LinkedIn é procurada na Gupy para escolher o anexo

## Context

O anexo certo depende de onde a pessoa se candidata: a Gupy pede texto nos campos (ADR 0008), os outros sites pedem o
PDF. Uma vaga do LinkedIn pode levar à Gupy, e o worker mandava o PDF por olhar só a fonte. A página pública do LinkedIn
esconde o destino atrás do login e mostra só se a candidatura é externa (`apply-link-offsite`) ou dentro dele
(`apply-link-onsite`). Numa amostra de 40 vagas do LinkedIn, a busca da Gupy por título e empresa achou 2, as duas
certas; uma delas com outra cidade e "Brasil" a mais no nome da empresa.

## Decision

Vaga do LinkedIn com candidatura externa e nota 50 ou mais é procurada na busca pública da Gupy, pelo mesmo leitor da
fonte (`GupyPortalSource.find_same`). Título e empresa iguais: ela recebe o texto da Gupy e o link de lá. Senão, o PDF.
A regra completa é o BR-022 do [CONTEXT.md](../../CONTEXT.md).

## Alternatives

- **Entrar no LinkedIn para ler o destino:** acerta sempre, mas login e cookie estão fora do escopo para sempre.
- **PDF e texto em toda vaga do LinkedIn:** não perde nenhuma, mas a maioria dos avisos levaria um arquivo inútil.
- **MCP de candidatos da Gupy:** oficial e sem login, mas só busca vagas, os mesmos dados que o leitor atual já traz, e
  seria um segundo protocolo para manter. Ele não edita o currículo da pessoa.
- **Comparar títulos parecidos, ou só o título:** acharia mais vagas, mas títulos comuns se repetem entre empresas, e o
  link levaria à vaga de outra.

## Trade-offs

- **We gain:** o anexo certo e o link direto, sem login e com uma consulta só por vaga que já vai sair.
- **We pay:** vaga confidencial ou escrita de outro jeito na Gupy continua com o PDF, sem aviso disso.
- **The rejected option would cost:** a conta de quem usa em risco (login), ou ruído em todo aviso (dois arquivos).

## Consequences

- A consulta divide o breaker com a fonte Gupy: um bloqueio nela para as duas até o tempo passar.
- Se o LinkedIn trocar o nome `apply-link-offsite`, a consulta para em silêncio e tudo volta ao PDF. O sinal é nenhuma
  vaga do LinkedIn chegar mais com "Candidatura na Gupy".
- A mesma vaga ainda pode chegar também pela fonte Gupy: a repetição segue como limite aceito (ADR 0007).
- Rever se a Gupy lançar um MCP que edite o currículo com o login da pessoa, ou se a página pública do portal mudar.
