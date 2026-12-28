# 17. InfoJobs pela busca pública, com o risco de termos aceito

## Context

O InfoJobs Brasil não tem API para ler vagas: a que existe é a do site da Espanha e pede credencial. A busca pública
(`/empregos.aspx`) e a página da vaga abrem sem login nem cookie, e uma busca também respondeu 200 a partir do Railway.
O [`robots.txt`](https://www.infojobs.com.br/robots.txt) não bloqueia nenhuma das duas.

Os termos proíbem a leitura automática. O
[aviso legal para candidatos](https://www.infojobs.com.br/legal/aviso-legal-para-candidatos__15727.aspx) pede para "não
utilizar mecanismos, software ou scripts", diz que cópias por "Robot/Crawler" estão "expressamente proibidas" e veda
incluir os anúncios em outros sites sem autorização por escrito. É o mesmo tipo de risco já aceito no LinkedIn
(ADR 0002).

## Decision

O InfoJobs pode entrar como fonte, e o risco de termos é aceito por quem mantém o projeto. A leitura fica no mínimo:

- uma página de busca por alternativa de `JOB_KEYWORDS`, sem os filtros do site: local, NOT no título, data e vagas já
  vistas são filtrados em memória;
- a página da vaga só para a vaga nova que passou nesses filtros;
- User-Agent próprio, sem login, sem cookie e sem se passar por navegador; o aviso chega só a quem usa, com o link de lá,
  e nenhum anúncio é republicado;
- 403 ou 429 para a fonte pelo tempo do breaker. Um bloqueio nunca é contornado.

## Alternatives

- **Deixar o InfoJobs de fora:** risco nenhum, mas perde as vagas que só saem lá.
- **Alerta de vagas do próprio InfoJobs, lido do email:** é o caminho oferecido pelo site, mas pede uma conta e acesso à
  caixa de entrada de quem usa.
- **Usar só a lista, sem abrir a vaga:** metade das páginas, mas a descrição vem cortada em cerca de 150 caracteres, e a
  nota não teria o que ler.

## Trade-offs

- **We gain:** mais uma fonte brasileira, com descrição, data e hora em dados estruturados (`JobPosting`).
- **We pay:** o risco de termos é direto, e filtrar em memória diminui as requisições, mas não tira a proibição. O HTML
  da lista muda sem aviso.
- **The rejected option would cost:** as vagas do InfoJobs (deixar de fora), ou uma credencial ampla (email).

## Consequences

- Quem roda o worker assume o risco e desliga a fonte com a variável dela (BR-025).
- A lista traz 20 vagas. Num termo muito procurado, o resumo de 7 dias pode não alcançar a semana inteira.
- Não ler página atrás de login nem as que o `robots.txt` bloqueia (`/detailvacancy.aspx`, `/candidate`, `/company`).
- Rever se o InfoJobs pedir para parar, se o bloqueio ficar permanente ou se surgir uma API de leitura no Brasil.
