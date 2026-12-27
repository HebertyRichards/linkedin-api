---
status: accepted
type: software
---

# 15. Templates Jinja2 para o aviso de vaga e o PDF do relatório

## Context

O HTML do email, o texto do Telegram e do WhatsApp e as tabelas do PDF do relatório (ADR 0014) eram montados por
concatenação dentro do Python, junto das regras. Mudar o visual pedia mexer em mais de um arquivo de código.

## Decision

O visual fica em `app/templates/`, um arquivo por peça: `job_alert.html` (email, Telegram e texto) e
`daily_report_pdf.html`. O Jinja2 preenche os dois, com escape ligado por padrão. O PDF sai do HTML pelo `write_html` do
`fpdf2`, que já é dependência. O Python entrega os dados prontos: que linhas existem e o que dizem é regra, e fica em
`services/`.

## Alternatives

- **Continuar com o HTML no Python:** nenhuma dependência a mais, mas visual e regra seguem no mesmo arquivo, e cada
  texto novo depende de alguém lembrar do `escape()`.
- **`string.Template`, da biblioteca padrão:** não tem repetição, condição nem escape, então a lista de vagas
  continuaria montada no Python.
- **WeasyPrint para o PDF:** aceita CSS completo, mas o ADR 0010 já o recusou pelas dependências de sistema.

## Trade-offs

- **We gain:** uma mudança de visual é um arquivo só; escape automático; nome de variável errado dá erro, e não um
  espaço em branco.
- **We pay:** duas dependências (Jinja2 e MarkupSafe); o `write_html` só conhece parte do HTML, sem CSS de verdade, e
  controla menos o espaço entre os blocos.
- **The rejected option would cost:** visual espalhado pelo código, a cada mensagem nova.

## Consequences

- O PDF do currículo continua desenhado em `services/resume_pdf.py`: já é um arquivo só, e o layout dele foi feito
  para os sistemas de triagem (ADR 0010).
- Erro de digitação num template só aparece quando ele é usado: os testes montam os dois.
- Rever se o relatório precisar de um layout que o `write_html` não faz.
