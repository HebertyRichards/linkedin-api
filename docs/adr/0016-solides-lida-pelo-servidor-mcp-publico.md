# 16. Sólides é lida pelo servidor MCP público dela

## Context

O ADR 0007 deixou a Sólides de fora por ter "só HTML ou token". Ela passou a oferecer um
[servidor MCP para candidatos](https://solides.com.br/lp/mcp-solides-vagas/), gratuito, sem chave, login nem cookie. Ele
busca vagas, da mais nova para a mais antiga, e traz a descrição completa de cada uma. Na Sólides a pessoa se candidata
com um perfil único, de campos digitados: a vaga diz quais são obrigatórios, e só algumas aceitam também um arquivo
(3 de 28 numa amostra), do qual o site extrai os mesmos campos.

## Decision

A Sólides entra como fonte (`app/sources/solides.py`), lida por esse servidor com o `httpx` do projeto: MCP aqui é só
JSON-RPC por POST. A busca vai sem local, e o worker filtra pelo `JOB_LOCATION` (BR-012). A vaga leva só o texto dos
campos do perfil, sem PDF. A regra completa é o BR-026 do [CONTEXT.md](../../CONTEXT.md).

## Alternatives

- **Ler o HTML do portal ou a API interna dele:** o HTML muda sem aviso, e a API pede um token que é do site.
- **A biblioteca oficial de MCP para Python:** cuida da sessão, mas traz dependências novas para três chamadas POST, e as
  chamadas sairiam do cliente HTTP e do breaker do projeto.
- **Usar o filtro de local da busca:** ele só entende `Cidade - UF` ou a sigla, e devolve zero vagas, sem erro, para
  `Brazil` e `São Paulo`, que são os valores do `JOB_LOCATION`.
- **Mandar o PDF:** a maioria das vagas não tem onde anexá-lo, e o que a empresa lê é o perfil.

## Trade-offs

- **We gain:** uma fonte oferecida para leitura automática, com a descrição completa em texto e sem dependência nova.
- **We pay:** uma sessão para manter e erros que chegam com status 200, que o código precisa procurar dentro da resposta.
- **The rejected option would cost:** um leitor de HTML que quebra em silêncio, ou um PDF sem lugar para anexar.

## Consequences

- A sessão fica aberta entre as leituras. Se o servidor a esquecer (404), o worker abre outra uma única vez; se nem
  assim responder, conta como falha só desta fonte.
- Vaga com letras no id não abre nem na página nem no detalhe do servidor: fica de fora de propósito.
- A data da vaga tem só o dia, então a folga da busca é de até dois dias; a lista de vagas vistas evita a repetição.
- A vaga do LinkedIn que se candidata na Sólides continua com o PDF: a procura do BR-022 só existe para a Gupy.
- Rever se o servidor passar a pedir login, ou se a Sólides passar a pedir um arquivo em toda vaga.
