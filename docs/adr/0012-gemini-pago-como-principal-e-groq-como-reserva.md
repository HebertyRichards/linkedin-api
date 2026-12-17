---
status: accepted
type: software
---

# 12. Gemini pago como principal e Groq como reserva

Substitui a [ADR 0005](0005-nota-por-ia-em-api-compativel-com-openai.md). O que ela decidiu e continua valendo
(nota por um modelo de chat no formato OpenAI, código preso ao contrato `ChatModel`, troca de provedor por variável
de ambiente) está repetido aqui.

## Context

A cota grátis da Groq limita quantas vagas recebem nota por dia: cada modelo tem o próprio limite de tokens por
minuto, e cada ciclo lê cinco fontes ao mesmo tempo. A ADR 0005 recusou o Gemini porque os termos do plano grátis
proíbem dado pessoal, e o prompt leva o currículo (sem o bloco `contato`, mas com empresas, cargos e formação).

Os termos da Gemini API dizem duas coisas que decidem o caso. No plano grátis, o Google usa o que é enviado para
melhorar os produtos, revisores humanos podem ler, e o pedido é não enviar informação pessoal. A API só é paga
quando a chave pertence a um projeto do Google Cloud com faturamento ativo, e aí o Google não usa os pedidos para
melhorar os produtos. Uma assinatura do app Gemini não torna a API paga. O Gemini tem um endpoint compatível com
OpenAI, então nenhum cliente novo é preciso.

## Decision

O provedor principal é o Gemini, pelo endpoint compatível com OpenAI
(`https://generativelanguage.googleapis.com/v1beta/openai`), com chave de um projeto com faturamento ativo: um
modelo Flash-Lite em `LLM_MODEL` para a nota e um Flash em `LLM_TAILOR_MODEL` para o currículo. A Groq vira a
reserva em `LLM_FALLBACK_*` (`openai/gpt-oss-20b`), pelo `FallbackChat` de `app/services/llm.py`. Sem chave
paga do Gemini, a Groq sozinha continua sendo o padrão do `settings.py`.

Os dois recebem `reasoning_effort: low` (`ChatClient` em `app/services/llm.py`): a partir do Gemini 3 o raciocínio
não desliga, e cada token de raciocínio sai da cota e do custo.

## Alternatives

- **Gemini grátis:** custo zero e cota maior que a da Groq, mas os termos pedem para não enviar dado pessoal e
  permitem leitura humana do currículo.
- **API nativa do Gemini, como faz outro projeto do autor:** dá acesso a recursos que o formato OpenAI não expõe,
  mas pede um segundo cliente para o mesmo contrato `ChatModel`, sem ganho para uma nota em JSON.
- **Groq como principal e Gemini como reserva:** mantém o custo perto de zero, mas a nota e o currículo passam a
  depender da cota grátis em todo ciclo, e o modelo maior fica de reserva.

## Trade-offs

- **We gain:** cota bem maior que a grátis, modelo melhor no currículo ajustado e a Groq de graça como reserva.
- **We pay:** custo por token, que deixa de ser zero; a mesma chave usada em outros projetos divide a cota do
  mesmo projeto do Google Cloud; um modelo de reserva só (o currículo cai no `gpt-oss-20b` quando o Gemini falha).
- **The rejected option would cost:** o currículo enviado sob termos que proíbem dado pessoal (Gemini grátis), ou
  um segundo cliente de IA para manter (API nativa).

## Consequences

- A chave do Gemini precisa estar num projeto com faturamento ativo; conferir o plano da chave no AI Studio antes
  de colocá-la em `LLM_API_KEY`. Uma chave sem faturamento funciona igual, e o erro não aparece em log nenhum.
- O suporte do Gemini ao formato OpenAI ainda é beta. Se ele recusar o `response_format` com schema estrito, o
  log mostra `LLM <modelo> refused: status 400` e a Groq responde no lugar: a vaga recebe nota, mas cada uma
  gasta uma chamada perdida até o breaker abrir.
- Rever se o Gemini responder 429 sem `Retry-After` (cada vaga tentaria quatro vezes antes da reserva), se o custo
  mensal passar do aceitável ou se os termos mudarem.
