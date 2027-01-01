# linkedin-api — regras de negócio

Um worker que lê buscas públicas de vagas (LinkedIn, Gupy, Remotar, Himalayas, Workable, Sólides e InfoJobs), dá a cada
vaga nova uma nota contra o currículo de quem usa e avisa por email, WhatsApp ou Telegram as que valem a candidatura, com um
currículo ajustado à vaga. Ele nunca se candidata. O que fica dentro e fora do projeto está no
[SCOPE.md](SCOPE.md); as decisões difíceis de desfazer, em [docs/adr/](docs/adr/).

## Business rules

Cada regra diz o que vale, por quê e onde o código aplica. Mudou uma regra: este arquivo muda na mesma alteração.

### Nota e envio

### BR-001: Só sai vaga com nota 50 ou mais, no modelo de trabalho escolhido

- **Rule:** uma vaga com nota abaixo de 50, fora do modelo de trabalho escolhido ou encerrada é marcada como vista e
  nunca sai, em nenhum canal. A nota que decide é a do currículo base. O modelo de trabalho é configurado assim:
  - `WORKPLACE_REMOTE` (padrão `true`) aceita vaga remota de qualquer lugar;
  - `WORKPLACE_HYBRID_IN` (padrão `BR`) e `WORKPLACE_ONSITE_IN` (obrigatória) listam onde vaga híbrida ou
    presencial é aceita: siglas dos estados (`SP,RJ`), cidades com o estado (`São Paulo/SP,Santo André/SP`) ou os dois
    juntos; `BR` é qualquer lugar do Brasil e vazio é nunca. Acento, maiúscula, espaço e hífen não contam;
  - cidade sem estado (`Santo André`) ou com sigla inválida não deixa o worker subir. Havendo cidade na lista, o boot
    confere os nomes uma vez na API pública do IBGE, que recebe só as siglas dos estados: cidade que não existe no
    estado para o boot e mostra o nome mais parecido; com o IBGE fora do ar, o worker sobe com um aviso no log;
  - sem `WORKPLACE_ONSITE_IN`, nem vazia, o worker não sobe. O log do boot mostra os modelos aceitos;
  - o `modelos_trabalho` do currículo não filtra vaga. Se ele pede "Presencial" e `WORKPLACE_ONSITE_IN` está vazia, o
    boot avisa no log;
  - o estado vem do local da vaga (`Campinas, SP`, `São Paulo, São Paulo, Brazil`). Vaga híbrida ou presencial
    cujo estado não dá para ler (só `Brazil`) é descartada. A cidade é a primeira parte do local e só vale com o estado
    depois dela: `São Paulo, Brazil` e `Greater São Paulo Area` não têm cidade, e só passam por `SP` ou `BR`;
  - vaga em que a IA não achou o modelo de trabalho (`unknown`) passa;
  - a vaga encerrada é descartada antes de qualquer chamada à IA. Com a nota já guardada e sem currículo pronto, a página
    é aberta de novo e vale a mesma regra. Na Sólides, que não informa a situação, encerrada é a vaga que o servidor não
    encontra mais; no InfoJobs, a que a página diz que não está mais disponível.
- **Why:** o aviso tem que valer a candidatura; marcar a descartada evita gastar a cota da IA com ela de novo. O
  modelo de trabalho por estado ou cidade deixa aceitar híbrido perto de casa e só remoto longe. A cidade vai com o
  estado porque o nome se repete (Santo André existe em SP e na PB), e é conferida porque um erro de digitação
  descartaria todas as vagas dela em silêncio. Vaga presencial é exceção em
  programação e quase a regra em enfermagem, transporte ou loja: nenhum padrão serve para todos, e a vaga descartada
  não volta, então a escolha é de quem configura.
- **Enforced in:** `MIN_SCORE` em `app/services/tailor.py`; `Watcher._assess` em `app/services/watcher.py`;
  `WorkplaceFilter` em `app/services/workplace.py`; `check_cities` em `app/services/cities.py`; `Settings` em
  `app/config/settings.py`; `log_start` em `app/main.py`.
- **Exceptions:** o `/vagas` lista qualquer nota (BR-015). A vaga com o currículo já pronto, que só espera um canal, não
  tem a página aberta de novo: pode sair encerrada.

### BR-002: Vaga sem nota espera

- **Rule:** com a IA fora, a cota esgotada ou a página da vaga indisponível, a vaga não sai nem é marcada: o próximo
  ciclo ou resumo dá a nota. A vaga que já tem nota (do `/vagas`) e ainda precisa da página para o currículo também
  espera: sem a página não dá para saber se ela encerrou.
  Por que a página falhou decide o que acontece com a vaga:
  - página quebrada (mudou de formato, por exemplo): na terceira falha, a vaga é desistida e marcada;
  - 403, 5xx ou rede pode ser da página ou do site todo: a vaga nunca é desistida. A partir da segunda falha, ela vai
    depois das outras da mesma fonte, e sai sozinha quando passa dos 7 dias do resumo (BR-013). Duas páginas seguidas
    assim param as páginas daquela fonte na mesma leitura; uma só não segura as outras;
  - no LinkedIn, o 403 em duas vagas diferentes, sem outra resposta entre elas, pausa também a busca; repetido numa vaga
    só, não. Exceção: no InfoJobs e na Sólides, um 403 na página de uma vaga já pausa a fonte toda;
  - 429, 999 ou breaker aberto: as páginas da fonte param na hora, e a vaga espera no mesmo lugar.

  Quando só o currículo ajustado falha, a vaga sai com o currículo padrão (BR-006); "Currículo ajustado
  indisponível", sem anexo, é só para quando nem o padrão pôde ser gerado.
  Resposta inválida (a IA respondeu, mas não com o JSON pedido) não é IA fora:
  - o 400 de JSON inválido ou cortado ganha uma nova tentativa no mesmo modelo; depois dela, ou num 200 com JSON
    inválido, a reserva responde, quando configurada;
  - se nenhum modelo deu uma nota válida e nenhum estava fora, conta 1 para a vaga; com 3, ela é desistida e marcada,
    com aviso no log. A contagem é separada da de páginas e zera quando o worker reinicia;
  - com a principal ou a reserva fora, a vaga espera e nada é contado. Erro do provedor dentro de uma resposta 200 é
    IA fora, mesmo que venha com um pedaço de texto;
  - no currículo ajustado, na segunda nota ou na tradução, a resposta inválida nunca descarta a vaga.
- **Why:** mandar vaga sem nota volta a encher o canal de ruído; uma página quebrada, ou uma vaga que sempre provoca
  resposta inválida, não pode ocupar todo resumo. Vaga encerrada não aceita candidatura, e a que ainda está aberta só
  chega mais tarde. Um bloqueio pode ser do site inteiro, e desistir perderia vaga boa; mas pode ser de uma página só,
  que na frente prenderia as outras da fonte a cada leitura.
- **Enforced in:** `Watcher._assess`, `Watcher._needs_page`, `Watcher._refused_last` e `_MAX_JOB_FAILURES` em
  `app/services/watcher.py`;
  `ChatClient` e `FallbackChat` em `app/services/llm.py`; `RESUME_DOWN` em `app/services/messages.py`.
- **Exceptions:** none

### BR-003: Vaga é marcada como vista só depois que um canal aceitou

- **Rule:** os ids viram vistos só quando um canal confirmou o envio (2xx). Com todos os canais fora, nada é marcado,
  e o próximo ciclo tenta de novo.
- **Why:** perder uma vaga é pior que recebê-la duas vezes ("pelo menos uma vez").
- **Enforced in:** `Watcher._notify` e `Watcher._digest` em `app/services/watcher.py`.
- **Exceptions:** vaga descartada (BR-001) e vaga desistida (BR-002) são marcadas sem envio.

### BR-004: A primeira leitura de uma busca é baseline

- **Rule:** na primeira resposta de cada busca (`fonte|busca|local`), o ciclo não envia nada nem marca nada como visto:
  o que veio e ainda não foi tratado fica para o próximo ciclo ou resumo. Mudar a busca ou o local cria uma baseline
  nova.
- **Why:** o que já estava publicado é do resumo do boot (BR-013), que acabou de gastar notas com ele. Marcar tudo como
  visto perdia a vaga que esse resumo não alcançou, não pontuou ou não entregou.
- **Enforced in:** `Watcher.cycle` em `app/services/watcher.py`; `SeenStore` em `app/state/seen_store.py`.
- **Exceptions:** none

### BR-005: Limites da nota

- **Rule:** a IA dá a nota com estas regras, e o código aplica as que o modelo não seguiu sozinho:
  - vaga sem prova de que o currículo serve vai no máximo a 30 (código). Prova é a vaga citar pelo nome uma habilidade
    ou tecnologia do currículo, ou a IA copiar um trecho da vaga e o trecho do currículo que o atende, e os dois
    existirem ali. Os idiomas, os registros (BR-028) e os níveis buscados do currículo não provam nada;
  - esse limite de 30 vale só para a nota base: ela decide o envio, e o currículo ajustado é o mesmo currículo;
  - currículo sem nenhuma habilidade ou tecnologia não deixa o worker subir;
  - inglês obrigatório acima do nível do currículo limita a 50 (código): a vaga que bate em todo o resto ainda
    sai, e qualquer outra lacuna a derruba;
  - vaga acima de todos os níveis buscados (`perfil_busca.niveis` no YAML) vai no máximo a 40 (código). A IA copia da vaga
    o trecho que diz o nível, e o limite só vale se ele está no título, na descrição ou no nível que a fonte informa, e
    se nem ele nem o título dizem um dos níveis buscados, em qualquer grafia ("Sr." é Sênior). Na dúvida, a vaga sai;
  - esse limite de nível vale só para a nota base: o nível é da vaga, e não do currículo ajustado;
  - o campo é o que a pessoa procura, não o nível que ela tem: um júnior que também quer pleno escreve os dois. Sem
    níveis, nada é limitado, e a IA nem recebe a regra;
  - não está acima: uma faixa com um nível buscado ("pleno a sênior"), a vaga que não diz o nível e o "Mid-Senior level"
    do LinkedIn sozinho. "Lead", "staff" e "especialista" só contam como sênior na profissão que usa a palavra assim:
    em software, sim; em Enfermeiro Especialista ou Staff Accountant, não;
  - vaga de outra profissão que não a do título do currículo (`titulo` no YAML) vai no máximo a 10, seja qual for
    a profissão. A profissão vem do currículo, e não de uma variável, para não haver duas fontes que discordam;
  - versão não é falta: "Java 17" vira "Java" antes de ir para a IA ("Java 5 anos" e "S3" ficam). Número que faz
    parte do nome fica: NR 10 e NR 35 são treinamentos diferentes, e um não prova o outro. Só
    software tem versão, e quem diz o que cada habilidade é (software, norma ou outra coisa) é a IA, numa pergunta só
    com o título e as habilidades do currículo, feita uma vez por execução. Habilidade que ela não devolve mantém o
    número; sem resposta válida, a vaga espera e nada é contado para ela (BR-002);
  - registro ou habilitação obrigatória que falta limita a 40, só para quem preencheu `registros` (BR-028);
  - "ou" é alternativa e "e" é soma; tecnologia parecida e item desejável baixam bem menos que um requisito.
- **Why:** sem essas regras a IA dava 100 a uma vaga de vendas de uma frase, contava versão como falta, aplicava o
  limite de sênior só às vezes e deixava passar vaga com inglês fluente para um currículo A2. Só a palavra igual não
  basta como prova: "Fará conciliações bancárias" é "Conciliação bancária" escrita de outro jeito, e a vaga boa sumia.
  "NR 10" e "PHP 8" têm a mesma forma: uma regra sobre o texto, ou uma lista de siglas, erra na profissão que ela não
  previu. Limitar uma lista fixa de cargos escondia a vaga sênior de quem procura sênior e cargos comuns fora de
  tecnologia. Um "sim ou não" da IA também não serviu: medido com o `gpt-oss-20b`, segurou vaga sênior de quem procura
  sênior e vaga que não diz o nível.
- **Enforced in:** `NO_EVIDENCE_MAX_SCORE`, `ENGLISH_MAX_SCORE`, `LEVEL_MAX_SCORE`, `JobAssessor._has_evidence`,
  `JobAssessor._above_levels`, `versioned_skills`, `without_versions` e os prompts em `app/services/assessor.py`; `load_profile` em
  `app/services/profile.py`.
- **Exceptions:** none

### BR-006: Duas notas na mensagem

- **Rule:** depois do ajuste, o mesmo modelo da nota dá uma segunda nota ao que vai no anexo, e a mensagem mostra as
  duas: a segunda com a diferença para a base, o motivo e o que ainda falta. Só a nota base decide o envio. Com a IA
  fora nessa hora, a vaga sai sem a segunda nota. Se a segunda nota ficar abaixo da base, o anexo é o currículo
  padrão (resumo, ordem, projeto e habilidades da base), e a mensagem diz isso em vez de mostrar a nota menor. As
  duas notas são dadas no idioma do YAML, antes da tradução (BR-021).
  - o currículo padrão também vai quando o ajuste falha (IA fora, resposta inválida ou arquivo que não pôde ser gerado).
    A mensagem diz "Falha ao montar o currículo ajustado. O padrão vai em anexo." e não há segunda nota. Vale para o PDF
    e para o texto dos campos;
  - esse padrão é traduzido (BR-021) se a IA ainda responde; se foi o arquivo que falhou, ele vai no idioma do YAML;
  - ele não fica guardado: se nenhum canal aceitar a mensagem, a próxima tentativa pede o ajuste à IA de novo.
- **Why:** quem recebe precisa saber quanto vale o arquivo enviado e o que melhorar. O ajuste só escolhe e reordena o
  que o currículo já tem: o que ainda falta depois dele falta no próprio currículo, e uma diferença grande entre as
  duas notas é ruído da IA, não uma melhora. Na falha do ajuste, a vaga vale a candidatura do mesmo jeito, e a nota
  dela já é a do currículo padrão.
- **Enforced in:** `JobAssessor.score_resume` em `app/services/assessor.py`; `ResumeTailor.tailor` em
  `app/services/tailor.py`; `_resume_lines` em `app/services/messages.py`.
- **Exceptions:** none

### Currículo ajustado

### BR-007: A IA escolhe, o código monta

- **Rule:** a IA só devolve ids de destaques, um projeto, habilidades e um resumo reescrito. Empresa, cargo, datas e
  formação vêm sempre do YAML; id que não existe é ignorado; habilidade fora do currículo cai;
  `habilidades_sob_demanda` só entra se a vaga citar; projeto `fixo: true` entra sempre, e a IA escolhe mais um.
  Depois disso, a IA só traduz o que o código montou, e o código confere a tradução (BR-021).
- **Why:** o currículo nunca pode afirmar algo que a pessoa não fez.
- **Enforced in:** `build_tailored` em `app/services/tailor.py`; `TailoredResume` em `app/schemas/resume.py`.
- **Exceptions:** na Gupy, na Sólides e no InfoJobs, todos os projetos entram (BR-009, BR-026, BR-027).

### BR-008: Resumo ajustado com falha segura

- **Rule:** o resumo é reescrito no idioma do YAML e volta ao original quando cita um termo técnico que o currículo
  não tem, um nível (júnior, pleno, sênior, em qualquer idioma) ou uma palavra do título da vaga que o currículo não
  tem. Ele descreve a pessoa, nunca as tarefas, o produto ou a área da vaga.
- **Why:** "plataforma de trading" num currículo sem trading parece mentira para quem lê.
- **Enforced in:** `safe_summary` e o prompt em `app/services/tailor.py`.
- **Exceptions:** palavra comum vinda da descrição não é barrada: dependeria de comparar texto livre.

### BR-009: Na Gupy, o texto dos campos em vez do PDF

- **Rule:** vaga da Gupy leva só `Gupy-<empresa>.txt`: cada bloco é um item de Experiência (empresa, cargo, início,
  fim ou atual, descrição), todo projeto entra como experiência com rótulo honesto (freelance com o cliente,
  projeto pessoal como "Projeto próprio: <nome>", e do mesmo jeito "Projeto voluntário" e "Projeto acadêmico"), e no
  fim vão as 30 habilidades mais ligadas à vaga. Projeto sem `inicio` pede para preencher em vez de inventar a data.
  Currículo sem projetos não os menciona.
- **Why:** a IA da Gupy só lê Experiência e Habilidades, não lê o PDF e não tem campo de projetos (ADR 0008).
- **Enforced in:** `ResumeTailor.tailor` em `app/services/tailor.py`; `gupy_resume` e `gupy_text` em
  `app/services/form_text.py`.
- **Exceptions:** vale também para a vaga do LinkedIn que se candidata na Gupy (BR-022). Os registros abrem as
  habilidades e têm um bloco com o número (BR-028).

### BR-026: Na Sólides, o texto dos campos do perfil em vez do PDF

- **Rule:** vaga da Sólides leva só `Solides-<empresa>.txt`, com os campos do perfil nesta ordem: Experiência (com todo
  projeto, no rótulo do BR-009), Formação, Registros (BR-028), Habilidades (todas, da mais ligada à vaga), Idiomas e
  Sobre mim (o resumo ajustado). O que o currículo não tem (grau da formação, nível da habilidade, data de projeto) sai como "preencha",
  nunca inventado; Formação ou Idiomas que o currículo não tem ficam de fora, sem o título. CPF, salário, endereço e as
  perguntas da vaga ficam com a pessoa. A segunda nota (BR-006) é dada contra esse texto.
- **Why:** lá a candidatura usa um perfil único, digitado em campos, e a maioria das vagas não tem onde anexar um
  arquivo (ADR 0016).
- **Enforced in:** `FORMS` e `solides_text` em `app/services/form_text.py`; `ResumeTailor.tailor` em
  `app/services/tailor.py`; `_resume_lines` em `app/services/messages.py`.
- **Exceptions:** a vaga do LinkedIn que se candidata na Sólides não é reconhecida e sai com o PDF. O perfil é o mesmo em
  todas as vagas de lá: trocar o texto para uma muda o que as outras mostram.

### BR-027: No InfoJobs, o texto dos campos do currículo de lá em vez do PDF

- **Rule:** vaga do InfoJobs leva só `InfoJobs-<empresa>.txt`, com os campos nesta ordem: Resumo profissional (o resumo
  ajustado), Experiência (com todo projeto, no rótulo do BR-009), Formação, Registros (BR-028), Habilidades (todas, da mais
  ligada à vaga) e Idiomas. O que o currículo não tem sai como na Sólides (BR-026). Nível hierárquico, área, pretensão salarial e as
  perguntas da vaga ficam com a pessoa. A segunda nota (BR-006) é dada contra esse texto.
- **Why:** lá a adequação à vaga sai dos [campos do formulário](https://supportcenter.infojobs.com.br/hc/pt-br/articles/41245641295249),
  e o arquivo anexado é só um complemento. O resumo vem primeiro porque os recrutadores buscam por palavras dele e das
  experiências.
- **Enforced in:** `FORMS` e `infojobs_text` em `app/services/form_text.py`; `ResumeTailor.tailor` em
  `app/services/tailor.py`; `_resume_lines` em `app/services/messages.py`.
- **Exceptions:** o currículo é o mesmo em todas as vagas de lá: trocar o texto para uma muda o que as próximas mostram.

### BR-022: Vaga do LinkedIn que se candidata na Gupy

- **Rule:** vaga do LinkedIn com candidatura fora dele é procurada na busca pública da Gupy pelo título, só depois de
  tirar nota 50 ou mais. É a mesma vaga quando o título e a empresa são iguais, sem contar acento, maiúscula, espaço,
  pontuação e palavras como "Brasil" e "Grupo"; a empresa também vale pelo subdomínio de carreira. Achada, ela segue o
  BR-009 (só o texto, sem PDF) e a mensagem mostra o link e o local da vaga na Gupy. Havendo mais de uma, vale a do
  local da vaga; sem nenhuma nele, a mais nova. Não achada, ou com a busca da Gupy fora, a vaga sai com o PDF.
- **Why:** o formato certo depende de onde a pessoa se candidata, não de onde a vaga foi lida. O LinkedIn esconde o
  destino atrás do login e mostra só que ele é externo (ADR 0013). O local não decide sozinho: a mesma vaga aparece com
  cidades diferentes nos dois sites.
- **Enforced in:** `JobDetails.external_apply`, lido em `app/sources/linkedin_guest.py`; `GupyPortalSource.find_same`
  em `app/sources/gupy_portal.py`; `ResumeTailor.tailor` em `app/services/tailor.py`; `_resume_lines` em
  `app/services/messages.py`.
- **Exceptions:** vaga confidencial, ou com título ou empresa escritos de outro jeito na Gupy, não é reconhecida e sai
  com o PDF. Com a Gupy desligada (BR-025), nenhuma é procurada.

### BR-010: O contato nunca vai para a IA

- **Rule:** o bloco `contato` do currículo só é lido para imprimir o PDF; nenhum prompt o inclui. O número de um
  registro (BR-028) segue a mesma regra.
- **Why:** dado pessoal que a nota e o ajuste não precisam (LGPD, minimização).
- **Enforced in:** `Resume` e `Contact` separados em `app/schemas/resume.py`.
- **Exceptions:** none

### BR-028: Registros profissionais e habilitações

- **Rule:** o campo opcional `registros` do YAML lista o que a lei exige para trabalhar (COREN, CRC, OAB, CNH, um
  treinamento obrigatório), cada um com `nome` e, se quiser, `numero`.
  - a IA lê só o nome. O número sai só no PDF e nos textos da Gupy, da Sólides e do InfoJobs. Seis dígitos ou mais no
    `nome`, mesmo com ponto, espaço ou hífen no meio, param o boot, com o pedido de mover para `numero`;
  - nome de seção quase certo (`registro`, `Registros`) também para o boot, como nas outras seções opcionais;
  - vaga que exige um registro que o currículo não tem vai no máximo a 40, e por isso não sai. O código só aplica o
    limite quando o nome que a IA devolveu está na vaga e não está em nenhuma parte do currículo. A comparação com os
    registros é pelas siglas, categorias e números: "CNH categoria B" é a "CNH B". Na dúvida, a vaga sai;
  - certificação em tecnologia, produto ou método nunca conta como registro que falta. Se ela cita um software do
    currículo, o código também recusa o limite: quem tem "Java 11" continua recebendo a vaga de "Java 17";
  - a tradução (BR-021) não recebe os registros: eles saem como foram escritos;
  - sem o campo, ou com ele vazio, nada muda na nota, no pedido à IA, no PDF nem nos textos;
  - chave do YAML que nada lê gera um aviso no boot, com o caminho dela (`contato.cnh`) e nunca o valor.
- **Why:** sem COREN ou CNH E a pessoa não pode ser contratada, por mais que o resto combine, e a nota tratava isso como
  uma lacuna qualquer. Quem não preencheu o campo pode ter o registro: o limite esconderia vagas boas sem avisar.
- **Enforced in:** `RegistrationName`, `Registration` e `unknown_keys` em `app/schemas/resume.py`; `load_profile` em
  `app/services/profile.py`; `_REGISTRATION_RULE`, `REGISTRATION_MAX_SCORE` e `JobAssessor._lacks_registration` em
  `app/services/assessor.py`; `render_pdf` em `app/services/resume_pdf.py`; `_registrations` e `gupy_resume` em
  `app/services/form_text.py`.
- **Exceptions:** só o prompt garante que a CNH E cobre as categorias D, C e B, e que item desejável não conta. Número com
  menos de seis dígitos no `nome` não é reconhecido. Certificação em software que o currículo não cita depende só do
  prompt. Quem preenche o campo precisa listar tudo o que tem: o que ficar de fora conta como falta.

### BR-021: Currículo no idioma da vaga

- **Rule:** o YAML declara o idioma em que foi escrito (`idioma`, código ISO 639-1); sem ele, ou com um caractere que
  a fonte do PDF não imprime, o worker não sobe. A nota lê o idioma da vaga. Quando ele é outro, o currículo que vai
  no anexo é traduzido pela IA como último passo, depois das duas notas e da escolha do padrão. Empresa, nome de
  projeto, tecnologias, habilidades, datas e contato não são traduzidos. O código confere cada item contra o original:
  todos os ids voltam, nenhum termo técnico (dígito, `.+#` ou maiúscula no meio), tecnologia, número ou nível de
  senioridade novo, tamanho limitado e tudo em Latin-1. Qualquer falha descarta a tradução inteira: o anexo sai no
  idioma do YAML, a mensagem diz "Tradução indisponível" e o log diz o motivo, com o termo recusado. Um idioma que a
  fonte não imprime (polonês, russo) é traduzido para o inglês. A mensagem mostra o idioma do anexo traduzido, e a
  Gupy segue a mesma regra, com os rótulos do formulário em português.
  - também não entra num item um nome que a vaga pede e o currículo não tem (Tasy, Revit, Kubernetes). Ele vem do que
    falta na nota da própria vaga, e não de uma lista no código: vale para qualquer profissão;
  - não é termo novo: a sigla que entrou no lugar de outra do item (UTI e ICU, ONG e NGO), o plural de uma sigla do
    original (APIs), um ordinal (5th), uma abreviação (e.g.) e a palavra com hífen em que cada parte passa
    (Full-Stack). Nenhuma lista de siglas no código: não entram mais siglas do que saíram, nem uma que a vaga pede e o
    currículo não tem (COREN não vira RN).
- **Why:** recrutador de vaga em outro idioma espera o currículo nesse idioma; a tradução não muda o que o currículo
  diz, então as notas valem para ela. A conferência mantém o BR-007 sem depender só do prompt, e recusar uma tradução
  certa custa caro: a vaga recebe o currículo no idioma errado.
- **Enforced in:** `Assessment.language` em `app/schemas/job.py`; `ResumeTailor.tailor`, `ResumeTailor._translated`,
  `translation_items`, `unfaithful`, `asked_names` e `_translated_acronyms` em `app/services/tailor.py`; `LABELS`,
  `labels_for` e `unprintable_fields` em `app/services/resume_pdf.py`; `load_profile` em `app/services/profile.py`;
  `UNTRANSLATED` em `app/services/messages.py` (ADR 0011).
- **Exceptions:** um verbo mais forte, um sentido mudado ou uma sigla trocada por outra que não quer dizer o mesmo não
  é pego pelo código, só pelo prompt. Também passa um nome inventado que a nota não listou como falta (ela lista até
  5), que a vaga também escreve em minúscula (Go e "go") ou numa tradução para o português, o idioma das faltas. Vaga
  sem idioma lido não é traduzida.

### Fontes e buscas

### BR-011: A mesma busca em todas as fontes

- **Rule:** `JOB_KEYWORDS` tem até 3 buscas na sintaxe do LinkedIn. Nas fontes que não entendem OR, cada alternativa
  vira uma requisição; os termos NOT são aplicados no título pelo worker, em todas as fontes. Toda fonte ligada
  (BR-025) é lida em todo ciclo, ao mesmo tempo; dentro de uma fonte, as buscas seguem uma por vez, espaçadas.
- **Why:** uma busca só para configurar, e uma fonte lenta ou bloqueada não segura as outras.
- **Enforced in:** `MAX_SEARCHES` em `app/config/settings.py`; `app/utils/search_query.py`;
  `TermSearchSource.fetch_recent` em `app/sources/base.py`; `Watcher._read_sources` em `app/services/watcher.py`.
- **Exceptions:** none

### BR-025: Quem usa escolhe as fontes

- **Rule:** cada fonte tem uma variável `SOURCE_<NOME>` (`SOURCE_LINKEDIN`, `SOURCE_GUPY`, `SOURCE_REMOTAR`,
  `SOURCE_HIMALAYAS`, `SOURCE_WORKABLE`, `SOURCE_SOLIDES`, `SOURCE_INFOJOBS`). Sem a variável, a fonte fica ligada. Com
  `false`, ela não recebe requisição nenhuma: nem no ciclo, nem no resumo, nem no `/vagas`, e não gera aviso de fonte caída. Com a Gupy desligada, a
  consulta do BR-022 também não é feita, e a vaga do LinkedIn sai com o PDF. Pelo menos uma fonte precisa ficar ligada,
  senão o boot para. Valor vazio ou que não é verdadeiro nem falso também para o boot, com o nome da variável.
- **Why:** nem toda fonte serve a todo currículo, e cada uma gasta notas da IA. Ligada por padrão, uma instalação que
  não mexe em nada continua lendo todas. Parar no valor errado evita achar que uma fonte foi desligada sem ter sido.
- **Enforced in:** `Settings.sources` e `Settings._channels_complete` em `app/config/settings.py`; `build_sources` em
  `app/sources/factory.py`; `source_rows` em `app/services/report_pdf.py`.
- **Exceptions:** uma variável com o nome escrito errado é ignorada, e a fonte continua ligada: a linha `Watching` do
  log, no boot, lista as fontes lidas.

### BR-012: O local da busca

- **Rule:** `JOB_LOCATION` aceita um lugar só e vai em inglês, como o LinkedIn escreve (`Brazil`, `São Paulo`). Na Gupy, na Sólides e no InfoJobs, fica a vaga cuja
  cidade, estado ou país (Brasil quando o estado vem preenchido) é a primeira parte do `JOB_LOCATION`, sem acento nem
  maiúscula; vaga sem local nenhum, ou de "Todo Brasil" no InfoJobs, passa. Remotar, Himalayas e Workable ficam só com o Brasil.
- **Why:** o LinkedIn ignora `Brasil` e volta vagas dos EUA; a Gupy também tem vagas fora do Brasil (Lisboa, Coimbra)
  e não informa o país: vaga do Brasil vem com o estado, a de fora com a cidade e o estado vazio. A busca da Sólides
  volta vazia, sem erro, para `Brazil` e `São Paulo`, então ela é feita sem local e o filtro é do worker. No InfoJobs também,
  para não usar os filtros do site (ADR 0017).
- **Enforced in:** `in_place` em `app/utils/place.py`, usado em `app/sources/gupy_portal.py`,
  `app/sources/solides.py` e `app/sources/infojobs.py`; `country=BR` em `app/sources/himalayas.py`;
  `COUNTRY` em `app/sources/workable.py`.
- **Exceptions:** um país que não é o Brasil só bate, na Gupy e na Sólides, pela cidade (`Lisbon` sim, `Portugal` não); vaga remota
  sem local, mas só para quem mora fora, passa (o país só aparece no texto, e a nota lê o texto).

### BR-024: Um bloqueio não deixa sempre as mesmas buscas para trás

- **Rule:** um bloqueio encerra a leitura daquela fonte, e a próxima leitura (ciclo, resumo ou `/vagas`) começa pela
  busca que ele cortou. Bloqueada logo na primeira, a próxima começa pela seguinte; com o breaker já aberto, a vez não
  muda. No boot, começa pela busca há mais tempo sem leitura. No ciclo, cada busca lê desde a sua última leitura, mais
  30 minutos, no mínimo 1 hora e no máximo 24. A leitura só conta depois que as vagas dela foram entregues ou
  descartadas; com todos os canais fora, não conta.
- **Why:** com a ordem fixa, as últimas buscas nunca eram lidas numa fonte que bloqueia no meio, e com a janela fixa a
  vaga publicada durante o bloqueio se perdia. Os 30 minutos cobrem a vaga que demora a aparecer na busca.
- **Enforced in:** `Watcher._read_searches`, `Watcher._first_search` e `Watcher._cycle_window` em
  `app/services/watcher.py`; `last_read` em `app/state/seen_store.py` (no `STATE_FILE`, quando há um).
- **Exceptions:** o resumo e o `/vagas` não contam como leitura: podem parar com vaga ainda sem nota. Vaga sem nota
  (BR-002) não segura a janela: ela espera o resumo. Uma busca com mais alternativas de OR do que a fonte aceita de uma
  vez nunca termina, só deixa de travar as outras. Sem `STATE_FILE`, um reinício volta a janela para 1 hora.

### Resumo e comandos

### BR-013: Resumo no boot e a cada 6 horas, em rodadas

- **Rule:** no boot, antes do primeiro ciclo, e depois a cada 6 horas, o resumo lê as vagas dos últimos 7 dias ainda
  não vistas, dá nota de 10 em 10 e para na primeira rodada com alguma 50+, mandando as daquela rodada numa mensagem.
  No máximo 5 rodadas. Nenhuma 50+: nenhuma mensagem.
  - uma fonte que para de dar as páginas das vagas (BR-002) sai das rodadas seguintes, que continuam com as outras;
  - com a IA fora, nenhuma página de vaga é aberta, e as vagas esperam;
  - entre dois resumos completos, só as fontes que ficaram para trás são lidas de novo: a que não respondeu, a cada
    ciclo até responder; a que ficou com vaga sem nota, 1 hora depois, no máximo 3 vezes. A vaga cuja página já falhou 2
    vezes por 403, 5xx ou rede (BR-002) não pede essa leitura extra: espera o próximo resumo completo;
  - com todas as fontes ou todos os canais fora, o resumo continua pendente e roda de novo no próximo ciclo.
- **Why:** o deploy já traz as vagas que batem com o currículo, sem esperar 6 horas: o primeiro ciclo só faz a
  baseline (BR-004), e sem o resumo no boot nada chegaria. Sete dias deixam de fora a vaga antiga, que costuma
  estar preenchida. Um resumo gasta até 50 notas, então cada deploy também gasta. Uma
  fonte com problema não pode calar as outras nem fazê-las gastar notas e leituras de novo, e o limite de 3 vezes evita
  insistir num bloqueio longo.
- **Enforced in:** `DIGEST_WINDOW_SECONDS`, `DIGEST_EVERY`, `MAX_DIGEST_ROUNDS`, `DIGEST_RETRY_AFTER`,
  `MAX_DIGEST_RETRIES`, `Watcher.digest_if_due` e `Watcher._digest` em `app/services/watcher.py`; `ChatModel.available`
  em `app/services/llm.py`.
- **Exceptions:** a IA só é dada como fora depois de falhas seguidas, então as primeiras vagas de uma queda ainda abrem
  a página. O `/resumo` não marca nova leitura. Cada deploy zera o relógio de 6 horas. Sem `STATE_FILE`, o deploy esquece o que já foi enviado, e
  o resumo do boot pode mandar de novo uma vaga dos últimos 7 dias.

### BR-014: Comandos só do chat configurado

- **Rule:** o robô do Telegram atende `/resumo`, `/vagas` e `/status` (e `/start`) só do `TELEGRAM_CHAT_ID`; outro chat
  é ignorado sem resposta. `/resumo` e `/vagas` rodam no máximo uma vez a cada 30 minutos, cada um com o próprio
  relógio, e o `/resumo` não muda o horário do resumo automático. No boot, os comandos que chegaram com o robô
  desligado são pulados. Num grupo, qualquer membro pode mandar comando.
- **Why:** cada comando gasta até 50 notas e lê todas as fontes; um comando antigo não pode rodar depois de um deploy.
- **Enforced in:** `MANUAL_COOLDOWN` e `Commands` em `app/services/commands.py`; `TelegramInbox` em
  `app/channels/telegram.py`.
- **Exceptions:** none

### BR-015: `/vagas` só mostra

- **Rule:** `/vagas` lista as primeiras 20 vagas de qualquer data, vistas ou não, com qualquer nota (inclusive
  presencial e abaixo de 50), da maior para a menor, sem currículo e sem cópia por email. Só marca como vista a vaga
  encerrada, que fica de fora.
- **Why:** é uma consulta: não pode tirar do resumo uma vaga 50+, que depois sai com o currículo.
- **Enforced in:** `LIST_SIZE` e `Watcher.list_now` em `app/services/watcher.py`.
- **Exceptions:** com a IA ou a fonte fora, ou com resposta inválida da IA, a vaga aparece sem nota.

### Canais

### BR-016: Canal principal, reserva e cópia por email

- **Rule:** o aviso vai pelo `NOTIFY_PRIMARY`; se ele falhar ou estiver com o breaker aberto, pelos outros, na ordem
  email, WhatsApp, Telegram. O email, se configurado, recebe sempre uma cópia do que outro canal entregou; falha na
  cópia só vai para o log.
- **Why:** um canal fora não pode calar o aviso, e o email guarda o histórico com os anexos.
- **Enforced in:** `Dispatcher` em `app/services/dispatcher.py`; ordem dos canais em `app/config/settings.py`.
- **Exceptions:** a resposta ao `/vagas` não tem cópia. Se o principal der timeout e a reserva funcionar, o aviso pode
  chegar duas vezes.

### BR-017: Um destino só por canal

- **Rule:** o WhatsApp manda só para `WHATSAPP_TO`, confere `connectionState` antes e manda no máximo 6 mensagens por
  hora; o Telegram manda só para o `TELEGRAM_CHAT_ID` numérico. Nada lê contatos nem responde mensagens.
- **Why:** robô em número comum viola os termos do WhatsApp; o risco cai muito quando ele fala só com o próprio dono,
  sem contato frio.
- **Enforced in:** `HOURLY_CAP` em `app/channels/whatsapp.py`; validação de `WHATSAPP_TO` e `TELEGRAM_CHAT_ID` em
  `app/config/settings.py`.
- **Exceptions:** none

### BR-018: Várias vagas de uma vez vão juntas

- **Rule:** até 3 vagas novas no mesmo ciclo saem uma por mensagem; mais que isso, juntas, até 10 por mensagem.
- **Why:** o Resend grátis permite 100 emails por dia, e várias mensagens seguidas no WhatsApp parecem envio em massa.
- **Enforced in:** `SINGLE_LIMIT`, `MAX_PER_MESSAGE` e `batches` em `app/services/messages.py`.
- **Exceptions:** none

### BR-019: Aviso inteiro ou nada

- **Rule:** se qualquer parte de um aviso falhar no Telegram (um bloco de texto ou um arquivo), o aviso inteiro conta
  como falha e vai pelo próximo canal. A mensagem não tem horário no texto, e o PDF tem data de criação fixa.
- **Why:** não perder vaga nem currículo; e o mesmo aviso precisa dar a mesma chave de idempotência no Resend (corpo
  diferente na mesma chave dá 409).
- **Enforced in:** `TelegramNotifier` em `app/channels/telegram.py`; `job_message` em `app/services/messages.py`;
  `app/services/resume_pdf.py`.
- **Exceptions:** parte do aviso pode chegar repetida no Telegram, que não tem chave de idempotência.

### BR-020: Aviso de fonte caída

- **Rule:** uma fonte que falha por 1 hora seguida gera **um** aviso com o nome dela, e não repete até ela voltar. Cada
  fonte tem o próprio relógio, e toda leitura conta (ciclo, resumo ou `/vagas`): uma que responde zera o relógio.
  Página 200 sem vaga reconhecida conta como falha; busca sem resultado é "0 vagas".
  Com `ADMIN_EMAIL_TO`, o aviso vai só para esse email; se ele falhar, o próximo ciclo tenta de novo, e nunca pelos canais
  das vagas. Vazia, vai pelos canais das vagas. O título leva o nome do serviço.
- **Why:** um bloqueio não pode passar em silêncio, mas o 429 do IP do Railway costuma sumir em 15-30 minutos.
  O aviso é técnico: interessa a quem opera o robô, e não a quem recebe as vagas.
- **Enforced in:** `SOURCE_DOWN_ALERT_AFTER`, `Watcher._read_sources` e `Watcher._track_source_health` em `app/services/watcher.py`;
  `run` em `app/main.py`.
- **Exceptions:** um restart zera o relógio, e o aviso de uma fonte ainda fora pode chegar de novo.

### Relatório diário

### BR-023: Relatório do dia em PDF, só com `ADMIN_EMAIL_TO`

- **Rule:** com `ADMIN_EMAIL_TO` preenchida, o worker manda para esse email, à meia-noite de Brasília, um PDF do dia que
  acabou: vagas enviadas (total, por fonte e por canal), a lista delas (título, empresa, fonte, nota do currículo base e
  o motivo, da maior nota para a menor, sem currículo) e falhas (cada tipo de erro e aviso do log, com quantas vezes,
  a última hora e um exemplo). Vazia, nada disso existe: nem contagem, nem arquivo, nem envio.
  - vaga conta quando um canal a aceitou; a cópia por email conta no canal, e não no total;
  - dia sem vaga nem falha também gera relatório, com zeros;
  - fonte desligada (BR-025) só aparece no dia em que ainda enviou vaga;
  - envio que falha é repetido a cada hora, por até 7 dias; um relatório perdido nunca segura o aviso de vaga;
  - título, empresa e motivo ficam guardados só até o relatório do dia sair;
  - com `STATE_FILE`, a contagem fica em `daily-report.json`, na mesma pasta, e passa por deploy e queda; um dia que
    terminou com o worker desligado sai no boot. Sem `STATE_FILE`, ela recomeça a cada deploy, e o PDF diz desde que
    hora contou.
- **Why:** quem opera o robô para outras pessoas precisa saber se ele entregou e o que falhou sem abrir os logs. O zero
  também informa: a falta do email é o sinal de que o worker ou o Resend está fora.
- **Enforced in:** `DailyStats` e `FailureCounter` em `app/state/daily_stats.py`; `DailyReport` em
  `app/services/daily_report.py`; `render_report` em `app/services/report_pdf.py`, com o layout em
  `app/templates/daily_report_pdf.html`; `Dispatcher.deliver` em
  `app/services/dispatcher.py` (ADR 0014).
- **Exceptions:** a resposta ao `/vagas` e o aviso de fonte caída não contam como vaga enviada. Uma queda brusca perde
  até 1 minuto de contagem.

## Limites de chamadas

Números que o código segue; mudar um deles é mudar uma regra.

| Dependência | Breaker abre após | Fica aberto | Observação |
|---|---|---|---|
| LinkedIn | 3 falhas | 5 min, dobrando até 60 min | 403, 429 ou 999 abre na hora; na página da vaga, o 403 só abre em duas vagas seguidas (BR-002); respeita `Retry-After`, em segundos ou em data, até o limite de 60 min |
| Gupy, Remotar, Himalayas, Workable, Sólides, InfoJobs | 3 falhas | 5 min, dobrando até 60 min | 403 ou 429 abre na hora; 2 s entre alternativas; a consulta do BR-022 usa o breaker da Gupy; na Sólides, um erro dentro de uma resposta 200 também é falha |
| IA | 3 falhas | 60 s, dobrando até 60 min | `Retry-After` acima de 60 s (cota) não é repetido e abre pelo tempo informado, até o limite de 60 min; rede, 429 e 5xx: até 4 tentativas; JSON inválido do modelo (200 ou 400) não é falha; erro do provedor dentro de um 200 é |
| Resend | 5 falhas | 60 s | `Idempotency-Key` com o hash dos ids, guardada 24 h |
| Evolution | 5 falhas | 30 s | sem idempotência: repete só se a conexão falhou antes do envio, em 429 ou em 5xx; com `Retry-After` acima de 30 s, a reserva assume |
| Telegram | 5 falhas | 30 s | 429 com `retry_after` até 30 s espera e repete; acima disso, a reserva assume |

- Ciclo a cada `POLL_INTERVAL_SECONDS` (padrão 1800, mínimo 60), com ±20% de variação.
- Canais: até 2 novas tentativas, com espera crescente, só em erro de rede, 429 ou 5xx; nunca em timeout de leitura
  da Evolution ou do Telegram, que pode duplicar a mensagem.
- Cada falha de um serviço externo tem um id, `serviço.tipo` (`email.unauthorized`, `linkedin.rate_limited`,
  `llm.unusable_reply`), do catálogo em `app/errors.py` (ADR 0018), e o relatório do dia (BR-023) conta cada id à parte.
  No canal e na IA, o tipo decide se a chamada é repetida e se o log é erro ou aviso.
- Chave da IA recusada é `llm.unauthorized`: no Groq vem como 401; no Gemini, como 400 com o texto "Please pass a valid
  API key". Do texto do provedor, só o nome curto do erro (`model_not_found`) vai para o log.
- IBGE (BR-001): até 3 tentativas em erro de rede, 429 ou 5xx; outro erro não é repetido.
- Na busca de uma fonte, três tipos são bloqueio e param a leitura dela (BR-024): `rate_limited` (429 ou 999), `forbidden` (403) e
  `circuit_open`. Um 401, um 5xx, a rede ou uma página em outro formato (`layout_changed`) é falha comum.
- Descrição cortada em 6.000 caracteres antes da IA; notas guardadas em memória para até 500 vagas e currículos
  ajustados para até 100, para uma nova tentativa não gastar cota.

## Language

**Vaga**:
Um anúncio de emprego de uma fonte, identificado por `fonte:id`.
_Avoid_: job (no texto em português), anúncio

**Fonte**:
Um site de onde as vagas são lidas: LinkedIn, Gupy, Remotar, Himalayas, Workable ou Sólides.
_Avoid_: provedor (é o termo dos canais e da IA)

**Busca**:
Um dos termos de `JOB_KEYWORDS`, com OR e NOT.
_Avoid_: filtro, query

**Ciclo**:
Uma leitura das vagas novas em todas as fontes ligadas, a cada `POLL_INTERVAL_SECONDS`: a última hora, ou mais para a busca que
ficou para trás (BR-024).
_Avoid_: rodada (é a parte de um resumo)

**Resumo**:
A leitura das vagas dos últimos 7 dias no boot e a cada 6 horas (ou pelo `/resumo`), em rodadas de 10.
_Avoid_: digest (no texto em português), relatório (é o PDF do dia)

**Relatório diário**:
O PDF com as vagas enviadas e as falhas de um dia, mandado à meia-noite para `ADMIN_EMAIL_TO`.
_Avoid_: resumo

**Falha**:
Uma linha de aviso ou erro no log do worker; o relatório diário junta as do mesmo tipo.

**Baseline**:
A primeira leitura de uma busca por um ciclo: não envia nem marca nada como visto.

**Vista**:
Vaga já tratada (enviada ou descartada); não volta em ciclo nem em resumo.
_Avoid_: lida, enviada

**Nota**:
A nota de 0 a 100 da vaga contra o currículo base; decide o envio.

**Nota do currículo ajustado**:
A nota da mesma vaga contra o que vai no anexo; só informa. Abaixo da nota base, vai o currículo padrão.

**Currículo padrão**:
O currículo base no formato do anexo, com o resumo e a ordem do YAML, sem escolha da IA. Vai quando o ajustado falha ou
tira nota menor que a base.
_Avoid_: currículo original

**Currículo base**:
O YAML de `RESUME_FILE` ou `RESUME_YAML`, sem o bloco `contato` quando vai para a IA.

**Currículo ajustado**:
O currículo base com destaques, projetos e habilidades escolhidos e ordenados para uma vaga; vai como PDF.

**Registro**:
Registro em conselho, habilitação ou treinamento que a lei exige para um trabalho (COREN, OAB, CNH); fica em `registros`.
_Avoid_: certificação (a de tecnologia ou método é uma habilidade)

**Idioma do currículo**:
O idioma em que o YAML foi escrito (`idioma`); o ajuste e as notas acontecem nele.
_Avoid_: idiomas (é a lista de línguas que a pessoa fala)

**Tradução**:
O currículo ajustado no idioma da vaga, feito pela IA e conferido pelo código; só existe quando a vaga está em outro
idioma.

**Texto dos campos**:
O currículo ajustado no formato dos campos do site onde a pessoa se candidata; vai no lugar do PDF. Só existe para a
Gupy (**texto da Gupy**: Experiência e Habilidades) e para a Sólides (o perfil inteiro).

**Candidatura externa**:
Vaga do LinkedIn cujo botão de candidatura abre outro site; o LinkedIn não diz qual sem login.
_Avoid_: Easy Apply (é o contrário: a candidatura feita dentro do LinkedIn)

**Canal**:
Um meio de aviso: email (Resend), WhatsApp (Evolution) ou Telegram (Bot API).

## Relationships

- Uma **busca** é lida em toda **fonte**; cada **vaga** vem de uma fonte só.
- Uma **vaga** recebe uma **nota**; com nota 50+, ganha um **currículo ajustado** (ou **texto dos campos**) e a **nota do
  currículo ajustado**; em outro idioma, o anexo é a **tradução**.
- Um aviso sai por um **canal** e só então suas vagas viram **vistas**.

## Flagged ambiguities

- A mesma vaga publicada em duas fontes chega duas vezes: deduplicar por título e empresa foi descartado. O BR-022
  compara os dois só para escolher o formato do anexo, não para esconder uma das vagas.
