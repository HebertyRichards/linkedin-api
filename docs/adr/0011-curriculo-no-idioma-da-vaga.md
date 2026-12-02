---
status: accepted
type: business-rule
---

# 11. Currículo traduzido pela IA quando a vaga está em outro idioma

## Context

O anexo sai sempre no idioma em que o YAML foi escrito, qualquer que seja o idioma da vaga. Vaga em outro idioma é
comum no LinkedIn (empresa de fora com time no Brasil) e na Himalayas, e aparece no Workable; para esse recrutador,
o padrão é currículo no idioma da vaga, e um PDF em outro idioma costuma ser ignorado.

Além disso, o código supõe que o YAML está em português:

- o prompt do ajuste pede o resumo "in Brazilian Portuguese" e lista os níveis proibidos só em português (júnior,
  pleno, sênior) (`app/services/tailor.py`);
- as instruções dos prompts estão em inglês, mas os rótulos dos dados estão em português e os prompts se referem a
  eles por esse nome: "DESTAQUES", "PROJETOS PARA ESCOLHER", "SÓ SE A VAGA CITAR", "RESUMO ATUAL", "VAGA"
  (`_choices_text`), "Título", "Níveis buscados", "Idiomas", "atual" (`Resume.prompt_text`), "Descrição", "Nível"
  (`job_text`). Com um YAML em inglês, o modelo recebe idiomas misturados e devolve o resumo em português;
- o PDF tem títulos, meses e "Atual" fixos em português (`app/services/resume_pdf.py`), e a fonte embutida só
  imprime Latin-1 (ADR 0010);
- `safe_summary` trata palavra com maiúscula no meio da frase como termo técnico: num idioma em que todo substantivo
  tem maiúscula (alemão), um substantivo que não está no YAML derruba o resumo ajustado;
- `Job` e `JobDetails` não guardam o idioma da vaga, e nada no ciclo o descobre;
- a nota não mede o idioma do currículo contra o da vaga, então nem a segunda nota (BR-006) nem
  `scripts/bench_scores.py` mostram o problema.

Traduzir não muda o que o currículo diz: a nota de um currículo traduzido é a mesma do original. Muda só se o
recrutador consegue ler. O risco está no BR-007 (o currículo nunca afirma algo que a pessoa não fez): hoje ele vale
porque o código monta o texto a partir do YAML, e uma tradução é texto livre da IA.

## Decision

O YAML declara o próprio idioma, qualquer um. O currículo é montado e avaliado nesse idioma e, quando a vaga está
em outro, é traduzido pela IA no fim, numa chamada própria, com o currículo montado e a vaga como contexto. O código
confere a tradução antes de imprimir; se ela falhar, o anexo sai no idioma do YAML.

- **Idioma do currículo:** um campo obrigatório do YAML com o código ISO 639-1 do idioma em que ele foi escrito
  (`pt`, `en`, `es`, `de`, `it`...). Não há lista de idiomas aceitos: o que o boot confere é o formato do código e
  se o texto do YAML cabe na fonte do PDF. YAML sem o campo, com código fora do formato ou com caractere fora do
  Latin-1 não sobe, e o erro diz o nome do campo, nunca o conteúdo.
- **Idioma da vaga:** a nota, que já lê a vaga inteira, devolve também `language` (ISO 639-1, mesmo formato). Nenhuma
  chamada a mais, nenhuma dependência nova, e a chamada longa só roda para a vaga que precisa dela.
- **Ordem:** nota base, ajuste, segunda nota (BR-006) e escolha entre ajustado e padrão continuam no idioma do YAML,
  e `safe_summary` confere o resumo contra o YAML no mesmo idioma. Só o currículo que vai no anexo é traduzido,
  depois de tudo isso.
- **Quando traduz:** o idioma da vaga é diferente do idioma do YAML. O anexo sai no idioma da vaga; se a tradução
  tiver caractere fora do Latin-1 (polonês, russo, japonês), a tradução vai para o inglês, e se o YAML já é em
  inglês, não traduz. Vaga sem idioma lido não é traduzida.
- **A chamada:** usa o modelo do ajuste (`LLM_TAILOR_MODEL`). Recebe o currículo montado, sem o bloco `contato`
  (BR-010), como itens com id (título, resumo, cada cargo, cada destaque, formação, idiomas), o código do idioma de
  origem e de destino e o texto da vaga, só para o vocabulário e o registro. Devolve o mesmo id com o texto
  traduzido e os rótulos do PDF no idioma de destino. O prompt manda traduzir com fidelidade: nada da vaga entra
  como experiência, nenhum verbo fica mais forte ("participei" não vira "led"), nenhum nível de senioridade é
  acrescentado.
- **O que não é traduzido:** empresa, nome de projeto, tecnologias, habilidades e datas.
- **Conferência no código, item por item, com sinais que valem em qualquer idioma** (maiúscula não é um deles):
  todo id do original volta uma vez só; um termo com dígito, `.+#` ou maiúscula no meio da palavra ("TypeScript")
  existe no item original; nenhuma tecnologia ou habilidade do YAML aparece num item que não a tem no original; os
  números são os mesmos; os níveis de idioma (A1 a C2) são os mesmos; cada texto fica abaixo de um limite de tamanho
  e tudo cabe no Latin-1. Qualquer falha descarta a tradução inteira.
- **Falha:** com a IA fora, a cota esgotada ou a conferência reprovada, a vaga sai com o anexo no idioma do YAML, e a
  mensagem diz "Tradução indisponível". A tradução nunca segura o envio, e nunca sai um PDF misturado.
- **Prompts:** instrução e rótulos dos dados em inglês, sem nome em português. O idioma de saída é sempre dito no
  prompt pelo código: o resumo ajustado sai no idioma do YAML, a tradução no idioma de destino. `reasons` e `gaps`
  da nota continuam em português, porque vão para a mensagem, e a mensagem é em português. A proibição de nível de
  senioridade no resumo é dita pela ideia ("never state a seniority level, in any language"), não por uma lista de
  palavras em português.
- **Rótulos do PDF** (títulos das seções e "Atual"): para o idioma do YAML, uma tabela no código com os idiomas
  mais comuns, e um bloco `rotulos` no YAML para os outros (obrigatório quando o código não tem o idioma; sobrescreve
  a tabela quando presente). Para o idioma de destino, a tabela, ou a tradução quando a tabela não tem o idioma,
  conferidos por tamanho. Os meses vêm de uma tabela por idioma; um idioma sem ela imprime a data como `MM/AAAA`. A
  data de criação continua fixa (BR-019).
- **Gupy:** segue a mesma regra para o conteúdo; os rótulos do texto ("Empresa:", "Cargo:") seguem o formulário da
  Gupy, que é em português (ADR 0008).
- **Mensagem:** continua em português e diz o idioma do anexo. A nota mostrada é a do currículo no idioma do YAML.

## Alternatives

- **Uma lista fechada de idiomas para o YAML:** o código conheceria rótulos e palavras de nível de cada um, mas quem
  escreve o currículo num idioma de fora da lista fica sem o worker.
- **Detectar o idioma do YAML no boot:** dispensa o campo, mas adivinha algo que quem escreveu o YAML já sabe.
- **Detector de idioma local, em código nativo (lingua em Rust, fastText em C++):** determinístico e não depende da
  leitura da IA. A velocidade não pesa nos dois lados: o ciclo espera segundos pela rede e pela IA, e detectar o
  idioma de 6.000 caracteres leva milissegundos até em Python puro. Custa uma dependência nativa com wheel para o
  Docker slim e para o Windows, com o modelo de idiomas embutido, para um dado que a nota já devolve de graça.
- **Tradução local (CTranslate2, Argos Translate):** sem cota, mas um modelo por par de idiomas, RAM no Railway e
  qualidade abaixo da IA num texto de currículo, sem a vaga como contexto.
- **Detectar o idioma dentro da chamada de tradução:** uma chamada só, mas a chamada longa rodaria em toda vaga 50+,
  quase todas no idioma do YAML, para descobrir que não há o que traduzir.
- **Uma versão por idioma escrita à mão no YAML (`texto_en`...):** nada de texto livre da IA, mas cada destaque novo
  precisa de um par em cada idioma.
- **Traduzir antes da segunda nota:** a nota não muda com o idioma, e o `safe_summary` teria que conferir um texto em
  idioma diferente do YAML.
- **Fonte Unicode no PDF já agora:** abriria cirílico, grego e polonês, mas é outra decisão, sobre o ADR 0010, com o
  custo de embutir um arquivo de fonte (e fontes à parte para chinês, japonês e coreano).
- **Manter no idioma do YAML:** custo zero, e a vaga em outro idioma continua recebendo um anexo que o recrutador não
  lê.

## Trade-offs

- **We gain:** o YAML pode ser escrito em qualquer idioma que a fonte imprime, e a vaga em outro idioma recebe o
  currículo no idioma dela, sem quem usa manter uma segunda versão; os prompts deixam de misturar idiomas.
- **We pay:** uma chamada longa a mais por vaga 50+ em outro idioma, na cota do modelo do ajuste. A tradução varia
  entre execuções. A conferência pega número, nível de idioma e termo técnico com dígito, símbolo ou maiúscula no
  meio, mas não pega uma tecnologia nova escrita só com a inicial maiúscula ("Kafka"), um verbo mais forte nem um
  sentido mudado: isso fica só com o prompt. O idioma da vaga depende da leitura da IA na nota, que pode errar numa
  vaga bilíngue. Um YAML num idioma fora da tabela precisa trazer os rótulos. Idiomas fora do Latin-1 recebem o
  anexo em inglês até a fonte mudar.
- **The rejected option would cost:** quem escreve num idioma de fora de uma lista fica sem o worker; uma dependência
  nativa para um dado que já vem de graça; uma tradução pior sem contexto; uma chamada longa em quase toda vaga; ou
  um anexo que o recrutador não lê.

## Consequences

- O CONTEXT.md ganha uma regra para o idioma do currículo e a tradução (ordem, conferência, falha), e o BR-007 passa
  a dizer que a IA também traduz o que o código montou e o código confere.
- O `curriculo.example.yaml` e o README mostram o campo do idioma e o bloco `rotulos`.
- O schema da nota ganha `language`; `Assessment` o guarda e o watcher o passa ao ajuste.
- A tradução fica no cache dos currículos ajustados (100): uma nova tentativa manda o mesmo arquivo, sem outra
  chamada e com o mesmo corpo para a chave de idempotência do Resend (BR-019).
- O timeout de 60 s de `app/services/llm.py` pode ser curto para uma saída longa no modelo reserva: a tradução pode
  precisar de um timeout próprio.
- O limite de inglês da nota (BR-005) não muda: o nível vem de "Idiomas" do YAML, em qualquer idioma do anexo.
- Num YAML em alemão, o resumo ajustado cai mais vezes no `safe_summary` (falha segura: perde só a reescrita).
- `scripts/bench_scores.py` passa a mostrar o idioma de cada vaga e do anexo.
- Imprimir idiomas fora do Latin-1 é um ADR novo que substitui o ADR 0010.
- Rever se a conferência reprovar muitas traduções, se a IA errar o idioma com frequência, ou se aparecer um
  currículo traduzido afirmando algo que o original não diz.
