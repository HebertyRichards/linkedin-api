# linkedin-api

Um worker pequeno que acompanha buscas de vagas no **LinkedIn**, na **Gupy**, no **Remotar**, no **Himalayas**, no
**Workable**, na **Sólides** e no **InfoJobs** e avisa por **email (Resend)**, **WhatsApp (Evolution API)** ou **Telegram (Bot API)** quando aparece uma
vaga nova que combina com o seu currículo, com candidatura simplificada ou não. Cada vaga do aviso termina com a fonte
dela, que é onde você se candidata. Pelo menos um canal configurado precisa aceitar cada aviso; os outros são a reserva.

Ele não se candidata por você e não precisa de banco de dados.

> **Leia isto antes.** O LinkedIn não tem API oficial para isso (veja o
> [ADR 0002](docs/adr/0002-busca-publica-do-linkedin-sem-login.md)). O worker lê a busca pública de vagas, sem login.
> O contrato de uso do LinkedIn (§8.2) proíbe acesso automatizado, então o risco de bloqueio é seu. O worker mantém
> esse risco baixo de propósito: poucas requisições por ciclo, sem login, sem cookies, e ele recua quando o LinkedIn
> responde 429. Nunca use com uma sessão logada.
>
> As outras fontes são lidas do mesmo jeito, sem chave, sem login e sem cookies: a página pública de busca da Gupy
> (`portal.gupy.io`, pelo JSON embutido nela), o JSON dos sites do Remotar e do Workable (não documentado), a API
> pública do Himalayas (documentada) e o [servidor MCP](https://solides.com.br/lp/mcp-solides-vagas/) que a Sólides
> oferece para buscar vagas. O InfoJobs é lido pela página pública de busca e pela página de cada vaga nova, e o aviso legal
> dele também proíbe a leitura automática ([ADR 0017](docs/adr/0017-infojobs-pela-busca-publica-com-o-risco-de-termos.md)).
> Qualquer uma pode mudar sem aviso, e o risco com os termos de uso é do mesmo tipo.
> Cada fonte é lida uma vez por ciclo (`POLL_INTERVAL_SECONDS`, 30 min por padrão), todas ao mesmo tempo.

## Tecnologias

- **Python 3.13+**, `asyncio` (cada fonte é uma tarefa no mesmo loop)
- **httpx**: todas as chamadas HTTP (fontes, IA, Resend, Evolution, Telegram), com timeout e novas tentativas
- **Pydantic** e **pydantic-settings**: os modelos de vaga e de currículo, e o `.env` validado no boot
- **PyYAML**: lê o currículo
- **fpdf2**: o PDF do currículo ajustado e o do relatório diário
- **Jinja2**: o visual do aviso de vaga e do relatório diário (`app/templates/`)
- **IA**: qualquer API de chat compatível com a da OpenAI que devolva JSON estruturado (Gemini com faturamento como
  principal e Groq como reserva, ou só o plano grátis do Groq)
- **Ferramentas**: pytest + pytest-asyncio, mypy (strict), ruff, gitleaks (pre-commit e CI), uv (lockfile)
- **Execução**: imagem Docker (usuário sem root), publicada no Railway; ou qualquer máquina com Python

## Como funciona

"Todas as fontes" são as ligadas; por padrão, as seis ([Escolher as plataformas](#escolher-as-plataformas)).

```
no boot (antes do primeiro ciclo) e a cada 6 horas: resumo
  para cada busca, em todas as fontes: vagas dos últimos 7 dias (LinkedIn: f_TPR=r604800, até 3 páginas)
  dá nota às vagas ainda não vistas, de 10 em 10, até uma rodada ter alguma com 50 ou mais (no máximo
  5 rodadas, 50 notas); manda as 50+ daquela rodada numa mensagem; nenhuma em 5 rodadas: nenhuma mensagem
  fonte que não respondeu ou ficou com vaga sem nota: só ela é lida de novo, sem esperar as 6 horas nem repetir as outras
  /resumo no Telegram roda esse mesmo resumo na hora, sem mexer no relógio de 6 horas
  /vagas no Telegram lista 20 vagas de qualquer data, com qualquer nota; só marca como vista a encerrada

a cada ~30 min (±20%), todas as fontes ao mesmo tempo (uma tarefa asyncio cada; dentro da fonte, uma busca por vez)
  LinkedIn: para cada busca (máximo 3), vagas publicadas na última hora (f_TPR=r3600), até 3 páginas
  Gupy, Remotar, Himalayas, Workable, Sólides, InfoJobs: cada alternativa do OR é uma requisição (página 1, com 2 s de
    intervalo), vagas publicadas na última hora (na Sólides, que só informa o dia, desde a véspera); as aspas são
    retiradas
  um bloqueio encerra a leitura da fonte, e a próxima começa pela busca que ficou para trás; ela lê desde a sua
    última leitura (até 24 horas), então recupera as vagas publicadas durante o bloqueio
  título com um termo do NOT é descartado; nova = chave da vaga (fonte:id) ainda não vista
  primeira leitura de uma busca numa fonte = baseline: nada é enviado, e a vaga ainda não tratada fica para depois
  dá nota a cada vaga nova: 50 ou mais -> envia
    abaixo de 50, fora do modelo de trabalho escolhido ou encerrada -> marcada como vista, nunca enviada
  envio: canal principal -> canal reserva
  aceito -> guarda os ids    todos falharam -> ficam pendentes, e o próximo ciclo tenta de novo
```

- **Um aviso por vaga.** Quando chegam mais de 3 vagas novas num ciclo, elas vão juntas, até 10 por mensagem. Isso
  poupa a cota grátis do Resend (100 emails por dia) e evita que o WhatsApp pareça envio em massa.
- **Os links são montados a partir do id da vaga** (`https://www.linkedin.com/jobs/view/<id>/`), nunca copiados da
  página. O link da Gupy é `https://<empresa>.gupy.io/job/<token>`: o token sai do id, e só o subdomínio da empresa vem
  da página, aceito apenas como um rótulo de DNS único dentro de `gupy.io`. Os do Remotar, do Himalayas, do
  Workable, da Sólides e do InfoJobs são montados do mesmo jeito, com um id de formato conferido (`remotar.com.br/job/<n>`,
  `himalayas.app/companies/<empresa>/jobs/<slug>`, `jobs.workable.com/view/<codigo>`,
  `vagas.solides.com.br/vaga/<n>`, `www.infojobs.com.br/vaga-de-emprego__<n>.aspx`).
- **"Entregue" quer dizer que o provedor aceitou a mensagem** (um 2xx do Resend, da Evolution ou do Telegram). Se o
  canal principal der timeout depois de enviar e a reserva também funcionar, o aviso chega duas vezes. É o custo de
  garantir "pelo menos uma vez".
- **Só sai vaga com nota 50 ou mais, em qualquer canal.** Cada vaga nova recebe uma nota (0 a 100) contra o seu
  currículo, com o motivo e o que falta, e as melhores vêm primeiro. A IA (Gemini ou Groq, veja o
  [ADR 0012](docs/adr/0012-gemini-pago-como-principal-e-groq-como-reserva.md)) lê a página da vaga e o currículo sem o
  bloco de contato. Vaga abaixo de 50, encerrada ou fora do modelo de trabalho escolhido é marcada como vista e nunca
  sai. Com a IA ou a página da vaga fora do ar, a vaga não sai nem é marcada: um próximo ciclo ou resumo dá a nota. Só
  são deixadas de lado a vaga com a página quebrada 3 vezes (o site mudou o formato, não uma queda nem um bloqueio) e a
  em que a IA responde 3 vezes com uma nota inválida.
- **Você escolhe o modelo de trabalho.** Por padrão saem vagas remotas de qualquer lugar e híbridas em qualquer lugar do
  Brasil. Para as presenciais não há padrão: você diz em `WORKPLACE_ONSITE_IN` onde aceita. Veja
  [Trabalho presencial](#trabalho-presencial).
- **Toda vaga enviada leva um currículo ajustado a ela,** em PDF anexado ao email, com uma prévia no aviso (resumo,
  principais destaques, projetos). A IA só escolhe e ordena o que o YAML do currículo já tem e reescreve o resumo; o
  código confere cada escolha e descarta um resumo que cite tecnologia ou senioridade que o currículo não tem. O
  Telegram recebe o PDF logo depois do texto; o WhatsApp recebe só o texto. Vaga da Gupy recebe, no lugar do PDF, um
  arquivo de texto para colar nos campos da Gupy; a da Sólides e a do InfoJobs, um com os campos do perfil de lá. O que o currículo não
  tem (grau da formação, nível de cada habilidade) sai como "preencha". Se a IA não conseguir montar o ajustado, vai o
  currículo padrão, com o resumo e a ordem do YAML, e a mensagem avisa.
- **Vaga do LinkedIn com candidatura na Gupy também recebe esse texto,** mais o link e o local da Gupy. O LinkedIn
  esconde o destino atrás do login; por isso, uma vaga com nota 50+ e candidatura externa é procurada na busca pública
  da Gupy por título e empresa (uma requisição). Se não achar, ou se a Gupy estiver fora, ela vai com o PDF. Veja o
  [ADR 0013](docs/adr/0013-vaga-do-linkedin-procurada-na-gupy.md).
- **Vaga em outro idioma recebe o currículo nesse idioma.** A nota lê o idioma da vaga; quando não é o declarado no YAML
  (`idioma`), a IA traduz o currículo ajustado na última etapa, e o código confere cada item com o original (nada de
  tecnologia, número, nível de idioma ou senioridade nova). Se a tradução falhar, o currículo vai no idioma do YAML, e a
  mensagem avisa.
- **Se uma fonte falhar por 1 hora seguida,** você recebe um único aviso com o nome dela, no `ADMIN_EMAIL_TO` se ele
  estiver preenchido, ou nos canais das vagas. Ele não se repete até a fonte voltar. Falha é um erro, um bloqueio ou uma
  página que o worker não reconhece mais (o HTML ou o JSON mudou, ou veio uma página de desafio). Uma resposta da Gupy,
  do Remotar, do Himalayas, do Workable, da Sólides ou do InfoJobs em que nenhuma vaga é reconhecida é falha, e não "0 vagas".
- **Um ciclo escreve uma linha no log** (`Cycle done: 2 of 2 search(es) answered, 1 new job(s)`) só quando achou vaga
  nova ou uma busca falhou; um ciclo sem novidade sai em `DEBUG`. A linha `Digest done`, a cada 6 horas, mostra que o
  worker está vivo: `Digest done: 2 job(s) sent, 20 looked at, 15 scored and 4 pending of 60 not seen yet` (a diferença
  são as vagas encerradas ou abandonadas). Um bloqueio (429) para a leitura daquela fonte ali mesmo, com um aviso só, que
  diz em qual requisição da leitura ele veio e a espera pedida pelo site (`Retry-After`), em segundos. Os logs vão para
  o stdout.
- **O log conta o que houve com cada vaga** pela chave dela (`fonte:id`): `Delivered via telegram jobs=gupy:123` na
  entrega e, na que ficou para a próxima leitura, a causa: `Page blocked` (o site recusou), `Page unavailable`,
  `AI key refused` (confira a `LLM_API_KEY`), `AI quota`, `AI down` (sem resposta ou erro do provedor), `AI reply unusable`
  ou `AI error` (outra recusa, como um nome de modelo errado). Cada linha traz também o nome do serviço (`SERVICE_NAME`).
- **`STATE_FILE` preenchida e o arquivo não existe:** um aviso no log ao subir. É normal só na primeira vez; depois de um
  deploy, quer dizer que o serviço está sem o volume.

## Variáveis de ambiente

Você precisa de **um canal completo**. O recomendado é ter pelo menos dois: com um só não há reserva, apenas uma nova
tentativa no próximo ciclo. Um canal preenchido pela metade para o worker no boot. O erro diz quais variáveis faltam e
nunca mostra os valores.

| Variável | Obrigatória | Padrão | O que é |
|---|---|---|---|
| `JOB_KEYWORDS` | sim | — | Até 3 buscas, separadas por vírgula: `python, typescript`, na sintaxe do LinkedIn (`(a OR b) NOT senior`). Teste cada termo antes na busca do LinkedIn: um termo que ele não reconhece é ignorado, e a busca devolve vaga de qualquer área. As outras fontes recebem o mesmo valor: cada alternativa do OR é uma requisição, as aspas são retiradas, e o worker aplica os termos do NOT no título |
| `JOB_LOCATION` | sim | — | Nome em **inglês**, como o LinkedIn escreve: `Brazil`, `São Paulo`. `Brasil` é ignorado pelo LinkedIn e devolve vagas dos EUA. Na Gupy, na Sólides e no InfoJobs ficam só as vagas cuja cidade, estado ou país é o informado (a Gupy tem vagas fora do Brasil também). Remotar, Himalayas e Workable ignoram este valor: são fixos no Brasil |
| `WORKPLACE_REMOTE` | não | `true` | `true` aceita vaga remota, de qualquer lugar |
| `WORKPLACE_HYBRID_IN` | não | `BR` | Onde aceitar vaga híbrida: siglas dos estados (`SP,RJ`) ou cidades com o estado (`São Paulo/SP,Santo André/SP`), separadas por vírgula, `BR` para qualquer lugar do Brasil ou vazio para nunca |
| `WORKPLACE_ONSITE_IN` | sim (pode ser vazia) | — | O mesmo para vaga presencial: `SP`, `SP,RJ`, `São Paulo/SP`, `BR`, ou vazia (`WORKPLACE_ONSITE_IN=`) para nunca. Sem ela o worker não sobe. Veja [Trabalho presencial](#trabalho-presencial). Vaga híbrida ou presencial cujo lugar não dá para ler é descartada; vaga em que a IA não achou o modelo de trabalho passa. Pelo menos um dos três modelos precisa ser aceito, senão o boot para |
| `SOURCE_LINKEDIN`, `SOURCE_GUPY`, `SOURCE_REMOTAR`, `SOURCE_HIMALAYAS`, `SOURCE_WORKABLE`, `SOURCE_SOLIDES`, `SOURCE_INFOJOBS` | não | `true` | Uma por plataforma: sem a variável, ela é lida; `false` desliga. Veja [Escolher as plataformas](#escolher-as-plataformas) |
| `RESEND_API_KEY` | email | — | Chave de API do Resend |
| `EMAIL_TO` | email | — | Quem recebe o email |
| `EMAIL_FROM` | não | `onboarding@resend.dev` | Remetente: `alerts@your-domain.com` ou `Alerts <alerts@your-domain.com>` |
| `EVOLUTION_API_URL` | WhatsApp | — | URL base da Evolution, com `https://` (`http` só para `localhost` ou `*.railway.internal`) |
| `EVOLUTION_API_KEY` | WhatsApp | — | O token da **instância** |
| `EVOLUTION_INSTANCE` | WhatsApp | — | Nome da instância |
| `WHATSAPP_TO` | WhatsApp | — | Seu número com código do país e DDD (`5511999999999`) ou o id de um grupo (`...@g.us`) |
| `TELEGRAM_BOT_TOKEN` | Telegram | — | Token do robô, dado pelo @BotFather (secreto) |
| `TELEGRAM_CHAT_ID` | Telegram | — | Id numérico da sua conversa com o robô (o de um grupo é negativo) |
| `NOTIFY_PRIMARY` | não | `whatsapp` | Canal tentado primeiro (`email`, `whatsapp` ou `telegram`); depois vêm email, WhatsApp e Telegram. O email, se configurado, recebe sempre uma cópia dos avisos de vaga |
| `POLL_INTERVAL_SECONDS` | não | `1800` | Segundos entre os ciclos, no mínimo 60 |
| `LLM_API_KEY` | sim | — | Nota das vagas: só sai vaga com 50 ou mais. Chave do Gemini, de um projeto com faturamento, ou uma chave grátis do Groq |
| `RESUME_FILE` | sim (ou `RESUME_YAML`) | — | Caminho do YAML do currículo (fora do Git). Para rodar local |
| `RESUME_YAML` | sim (ou `RESUME_FILE`) | — | O próprio YAML do currículo, colado como variável de várias linhas. Para o Railway |
| `LLM_API_URL` | não | `https://api.groq.com/openai/v1` | Qualquer API compatível com a da OpenAI; Gemini: `https://generativelanguage.googleapis.com/v1beta/openai` |
| `LLM_MODEL` | não | `openai/gpt-oss-20b` | Modelo que dá a nota |
| `LLM_TAILOR_MODEL` | não | `openai/gpt-oss-120b` | Modelo que ajusta o currículo (nota 50 ou mais) |
| `LLM_FALLBACK_API_URL` | não (as três ou nenhuma) | — | Segundo provedor compatível com a OpenAI, usado quando o primeiro não responde (por exemplo o Groq, `https://api.groq.com/openai/v1`) |
| `LLM_FALLBACK_API_KEY` | com a reserva | — | Chave desse provedor |
| `LLM_FALLBACK_MODEL` | com a reserva | — | Um modelo só para a nota e o currículo; precisa aceitar saída estruturada (json_schema) |
| `STATE_FILE` | não | só em memória | Caminho do arquivo com as vagas vistas e a última leitura de cada busca, por exemplo `/data/seen.json` num volume |
| `ADMIN_EMAIL_TO` | não | — (sem relatório) | Quem opera o worker: recebe o [relatório diário](#relatório-diário) e os avisos de fonte fora do ar. Precisa de `RESEND_API_KEY` |
| `LOG_LEVEL` | não | `INFO` | Nível do log |
| `APP_ENV` | não | `development` | `production` muda os logs para JSON |
| `SERVICE_NAME` | não | `linkedin-api` | Nome deste worker no log, nos avisos e no relatório, em qualquer hospedagem. Sem ela, vale a `RAILWAY_SERVICE_NAME`, que o Railway preenche sozinho |
| `LOG_JSON` | não | `false` | `true` muda os logs para JSON sem mexer no `APP_ENV` |

### Como conseguir cada valor

**Resend**
1. Crie uma conta em [resend.com](https://resend.com).
2. Vá em **API Keys → Create API Key**, escolha "Sending access" e coloque o resultado em `RESEND_API_KEY`.
3. Preencha `EMAIL_TO`. Sem um domínio verificado, o Resend só envia de `onboarding@resend.dev` e só para
   **o email da sua conta no Resend**, então `EMAIL_TO` precisa ser esse endereço. Qualquer outro falha no primeiro
   envio, e não no boot: o log mostra `status 403: You can only send testing emails to ...` e o aviso vai para o próximo
   canal. Resolva com o passo 4 ou coloque em `EMAIL_TO` o email da conta.
4. Para enviar a qualquer endereço, adicione um domínio em **Domains**, crie os registros DNS que o Resend mostra e
   coloque em `EMAIL_FROM` um endereço desse domínio.

**Evolution (WhatsApp)**
1. Use o servidor da Evolution que você já tem e coloque a URL pública dele em `EVOLUTION_API_URL`.
2. Crie uma **instância nova** com um **número dedicado**, e não um número pessoal ou de trabalho do qual você dependa.
   Mensagem iniciada por robô viola os termos do WhatsApp, e um número ligado pelo Baileys pode ser banido.
   ```bash
   curl -X POST "$EVOLUTION_API_URL/instance/create" \
     -H "apikey: $EVOLUTION_GLOBAL_KEY" -H "Content-Type: application/json" \
     -d '{"instanceName": "job-alerts", "integration": "WHATSAPP-BAILEYS", "qrcode": true}'
   ```
3. Com o celular do número dedicado, leia o QR code de `GET /instance/connect/job-alerts`.
4. Coloque em `EVOLUTION_API_KEY` o token da instância, e não a chave global. O token aparece na instância, no
   Evolution Manager.
5. Do seu celular, mande uma mensagem para o robô uma vez, para a conversa existir dos dois lados.
6. Para avisar um grupo, adicione o número do robô ao grupo e leia o id com
   `GET /group/fetchAllGroups/job-alerts?getParticipants=false`.

O worker envia só para `WHATSAPP_TO`. Ele nunca lê contatos nem responde mensagens.

**Telegram** (grátis, API oficial; os avisos chegam no aplicativo do Telegram no celular)
1. No Telegram, abra o **@BotFather**, mande `/newbot`, escolha um nome e coloque o token que ele der em
   `TELEGRAM_BOT_TOKEN`.
2. Abra o seu robô novo e mande `/start`: um robô só pode escrever para quem escreveu para ele antes.
3. Descubra o id da conversa uma vez: abra `https://api.telegram.org/bot<token>/getUpdates` em qualquer navegador (o do
   celular serve) e copie `message.chat.id` para `TELEGRAM_CHAT_ID`. Só um número é aceito, não um `@nome`.
4. Opcional: `NOTIFY_PRIMARY=telegram` para ele ser o primeiro.

Comandos, digitados na conversa com o robô:
- `/resumo`: roda o resumo na hora. As vagas chegam pelos canais de sempre, e o robô responde quantas saíram. Uma vez a
  cada 30 min (cada execução gasta até 50 notas da IA), e o resumo de 6 em 6 horas mantém o horário.
- `/vagas`: lista 20 vagas de qualquer data (vistas ou não), cada uma com a nota, da maior para a menor, com qualquer
  nota e modelo de trabalho. É só uma consulta: nenhum currículo é ajustado e só a vaga encerrada (que fica de fora) é
  marcada como vista; uma vaga com 50 ou mais ainda pode sair no resumo, com o currículo. Gasta até 20 notas da IA (vaga
  que já recebeu nota desde o boot não gasta); uma vez a cada 30 min.
- `/status` (ou `/start`): quando rodou o último ciclo e quando vem o próximo resumo automático.

O worker lê as mensagens do robô por long polling (`getUpdates`), então não há webhook nem porta. Só conta a mensagem
vinda de `TELEGRAM_CHAT_ID`; qualquer outra conversa é ignorada. Num grupo, todo membro pode mandar comandos. Um comando
enviado com o worker desligado é descartado. Duas instâncias lendo o mesmo robô (durante um deploy) recebem um 409 por
um momento; o worker espera 30 s e lê de novo. Se o token vazar, mande `/revoke` ao @BotFather e configure o novo.

### Trabalho presencial

Em programação, vaga presencial costuma ser exceção; em enfermagem, transporte ou loja, é quase a regra. Por isso
`WORKPLACE_ONSITE_IN` é obrigatória, e o worker não escolhe por você:

| O que você quer | Preencha |
|---|---|
| Presencial só no estado de São Paulo | `WORKPLACE_ONSITE_IN=SP` |
| Presencial em mais de um estado | `WORKPLACE_ONSITE_IN=SP,RJ` |
| Presencial em uma ou mais cidades | `WORKPLACE_ONSITE_IN=São Paulo/SP,Santo André/SP` |
| Presencial em uma cidade e em outro estado inteiro | `WORKPLACE_ONSITE_IN=Santo André/SP,RJ` |
| Presencial em qualquer lugar do Brasil | `WORKPLACE_ONSITE_IN=BR` |
| Nunca presencial | `WORKPLACE_ONSITE_IN=` |

- **Preencha antes de rodar.** A vaga recusada é marcada como vista: com `STATE_FILE`, mudar a variável depois não a traz
  de volta.
- **A cidade vai sempre com o estado** (`Santo André/SP`), porque há nomes repetidos. Acento e maiúscula não importam. O
  nome é conferido uma vez no boot, na lista do IBGE: se a cidade não existe, o worker não sobe e mostra o nome mais
  parecido. Com o IBGE fora do ar, ele sobe com um aviso no log.
- **`WORKPLACE_*` filtra, `JOB_LOCATION` busca.** Para cidades do mesmo estado, use o nome do estado, como
  `JOB_LOCATION=São Paulo`: no LinkedIn, ele trouxe vagas do estado, não só da capital. Na Gupy, na Sólides e no InfoJobs,
  isso deixa de fora a vaga remota ligada a outro estado. Para cidades de estados diferentes, use `Brazil`; vaga de outro
  lugar também recebe nota antes de ser descartada, e isso gasta a cota da IA.
- **O `modelos_trabalho` do currículo não filtra vaga.** Se ele diz "Presencial" e a variável está vazia, um aviso sai no
  log do boot.
- **Confira no log:** a linha `Watching ...`, no boot, mostra o que é aceito (`remote: yes, hybrid: BR, on-site: SP`).

### Escolher as plataformas

As seis plataformas vêm ligadas. Para desligar uma, crie a variável dela com `false` (por exemplo `SOURCE_REMOTAR=false`)
e publique de novo: ela não recebe mais nenhuma requisição, nem no ciclo, nem no resumo, nem no `/vagas`.

- **Para religar, apague a variável ou ponha `true`.** Em branco, o worker para no boot com o nome dela. As seis em
  `false` também param o boot.
- **Confira o nome:** uma variável escrita errado é ignorada, e a plataforma continua ligada. A linha
  `Watching ... on linkedin, gupy, ...` do log, no boot, mostra quais estão sendo lidas.
- **Remotar, Himalayas e Workable só trazem vagas do Brasil.** Se você busca em outro país, desligue as três.
- **`SOURCE_GUPY=false` também desliga a procura da vaga do LinkedIn na Gupy:** ela passa a ir com o PDF, sem o texto e
  o link da Gupy.
- **Com uma plataforma só, um bloqueio dela para todos os avisos** até ela voltar.

### Relatório diário

Preencha `ADMIN_EMAIL_TO` e, à meia-noite (horário de Brasília, UTC-3), esse endereço recebe um PDF do dia que acabou:
as vagas enviadas (total, por fonte, por canal e uma lista com título, empresa, fonte, nota e motivo) e cada tipo de
aviso e erro do log, com quantas vezes aconteceu, a última hora e um exemplo. Os avisos de fonte fora do ar também
passam a ir para ele, na hora, e não mais para os canais das vagas. Vazia: não há relatório, e esses avisos vão pelos
canais das vagas.

- É uma tarefa dentro do worker, e não um cron do Railway; não precisa de banco nem de acesso aos logs do Railway. Veja
  o [ADR 0014](docs/adr/0014-relatorio-diario-dentro-do-worker.md).
- **Coloque o `STATE_FILE` num volume** (veja [Publicar no Railway](#publicar-no-railway)). A contagem fica ao lado dele,
  em `daily-report.json`. Sem isso, um deploy recomeça a contagem, e o PDF diz desde que hora contou.
- Ele vai pelo Resend mesmo quando os avisos vão só por Telegram ou WhatsApp: nesse caso, preencha `RESEND_API_KEY` e
  deixe `EMAIL_TO` vazia. Sem um domínio verificado, o Resend só entrega no email da sua conta.
- Um worker por pessoa (um serviço do Railway para cada): preencha em cada serviço. O assunto e o PDF levam o nome do
  serviço (`SERVICE_NAME`; sem ela, vale a `RAILWAY_SERVICE_NAME`, que o Railway preenche sozinho).
- Opera o robô para outra pessoa? A lista mostra as vagas que ela recebeu e por que cada uma combina com o currículo
  dela: avise antes.
- Um dia sem nada para contar também gera relatório, com zeros: se o email não chegou, o worker ou o Resend está fora.

## O currículo

Toda nota e todo PDF ajustado saem de um currículo em YAML. Comece pelo
[`curriculo.example.yaml`](curriculo.example.yaml), com dados inventados e todos os campos. O bloco `contato` só é
impresso no PDF e nunca vai para a IA. `idioma` declara em que língua o YAML está escrito (ISO 639-1: `pt`, `en`,
`es`...); uma língua sem rótulos prontos para o PDF (há pt, en, es, fr, de, it) precisa do bloco `rotulos`. A fonte do
PDF só imprime Latin-1: um currículo com caractere fora disso para o boot. Um currículo com erro para o boot com o nome
do campo, nunca com o conteúdo.

`projetos`, `formacao` e `idiomas` são opcionais: sem a seção, nada do que é enviado a menciona, e o log do boot diz quais
estão vazias. Um nome quase certo (`formação`, `projeto`) para o boot e diz como corrigir. A nota também as lê: sem
`idiomas`, uma vaga que exige inglês conta isso como falta.

`perfil_busca.niveis` são os níveis que você **procura**, não o que você tem. A vaga acima de todos eles fica com nota 40 no
máximo e não é enviada: com `[Júnior]`, a de pleno não chega; para receber as duas, escreva `[Júnior, Pleno]`. Vazio ou
sem a linha, nenhum nível é limitado. A linha `Watching ...`, no log do boot, mostra os níveis em uso (`sought levels`).

`registros` também é opcional: registro profissional, habilitação ou treinamento que a lei exige (COREN, CRC, OAB, CNH).

```yaml
registros:
  - nome: COREN-SP ativo   # a IA lê só o nome
    numero: "000000"       # sai só no PDF e nos textos, nunca vai para a IA
  - CNH E                  # sem número, basta o nome
```

Ao preencher, liste **todos** os que você tem: a vaga que exige um que não está no currículo fica com nota 40 no máximo e
não é enviada. Sem o campo, nada muda. Certificação de tecnologia (Java, AWS) vai em `habilidades`. Uma chave que o worker
não conhece gera um aviso no log do boot, só com o nome dela.

Há três jeitos de entregar o currículo ao worker. Use só um: `RESUME_FILE` e `RESUME_YAML` juntas param o boot.

| Jeito | O que preencher | Melhor para |
|---|---|---|
| **Arquivo** | `RESUME_FILE=curriculo.yaml`, com o arquivo ao lado do `.env` (`curriculo*.yaml` fica fora do Git) | Rodar com Python na sua máquina |
| **Variável** | `RESUME_YAML` com o YAML inteiro, em várias linhas | Railway ou qualquer servidor sem um arquivo seu: Variables → New Variable e cole o arquivo. Para atualizar, edite a variável e publique de novo |
| **Arquivo montado no Docker** | o arquivo montado só para leitura, mais `RESUME_FILE` apontando para ele | Rodar a imagem Docker local. A imagem nunca contém um currículo (`.dockerignore`) |

Docker, na pasta do repositório:

```bash
docker build -t linkedin-api .
docker run --env-file .env -e RESUME_FILE=/app/curriculo.yaml \
  -v "$PWD/curriculo.yaml:/app/curriculo.yaml:ro" linkedin-api
```

`docker run --env-file` não lê valores de várias linhas; com Docker, use o arquivo, e não `RESUME_YAML`. Rodando local
o arquivo também é mais simples que `RESUME_YAML` no `.env`, porque as aspas do YAML teriam que ser escapadas.

## Rodar local

O Railway é opcional: o worker roda em qualquer máquina com **Python 3.13 ou mais novo** (`python --version`), enquanto
ela estiver ligada. Todos os canais funcionam local: email e Telegram só chamam as APIs deles, e o WhatsApp precisa de
um servidor da Evolution seu (Docker em `http://localhost` é aceito).

O `.env` mínimo: `JOB_KEYWORDS`, `JOB_LOCATION`, `WORKPLACE_ONSITE_IN`, `LLM_API_KEY`, `RESUME_FILE` e **um** canal
completo. O Telegram é o mais rápido de configurar (grátis, sem domínio). Coloque também `STATE_FILE=seen.json` (fora do
Git) para um reinício não esquecer as vagas já vistas.

1. Crie o seu currículo a partir do exemplo, com os seus dados (outros jeitos: [O currículo](#o-currículo)):

   ```bash
   cp curriculo.example.yaml curriculo.yaml
   cp .env.example .env    # preencha os valores, com RESUME_FILE=curriculo.yaml
   ```

   No PowerShell do Windows, use `copy` no lugar de `cp`.

2. Instale e rode. Você precisa do [uv](https://docs.astral.sh/uv/getting-started/installation/) (Windows:
   `winget install astral-sh.uv`). Ele cria a `.venv` com exatamente as versões do `uv.lock`.

   **Linux / macOS** (o `make` costuma já vir instalado):

   ```bash
   make install    # .venv + dependências
   make run
   ```

   **Windows com make.** Instale o GNU Make uma vez (`winget install ezwinports.make` ou `choco install make`), abra um
   terminal novo e use os mesmos `make install` e `make run`.

   **Windows sem make** (PowerShell):

   ```powershell
   uv sync --locked
   uv run python -m app.main
   ```

   Os outros comandos funcionam do mesmo jeito: `uv run pytest -q` no lugar de `make test` (veja cada um no
   [Makefile](Makefile)). Se o uv foi instalado pelo pip e o comando não é encontrado, use `python -m uv`.

O resumo roda logo no boot, com as vagas dos últimos 7 dias, e depois a cada 6 horas; cada deploy ou reinício roda o
resumo de novo e recomeça esse relógio. O primeiro ciclo só faz a baseline, sem enviar nada: a partir dele, cada vaga
ainda não vista com nota 50 ou mais gera um aviso. Para parar, Ctrl+C.

## Publicar no Railway

1. **New → GitHub Repo** e escolha este repositório. O Railway constrói o `Dockerfile`. Não precisa de porta nem de
   healthcheck: é um worker.
2. Em **Variables**, preencha as variáveis acima e `APP_ENV=production`.
3. **Recomendado:** guarde as vagas vistas e a última leitura de cada busca entre um deploy e outro. Sem isso, cada deploy começa uma baseline nova, e o
   resumo do boot pode mandar de novo uma vaga dos últimos 7 dias que você já recebeu.
   - Clique com o botão direito no serviço → **Attach Volume**, com o caminho `/data`.
   - Preencha `STATE_FILE=/data/seen.json`.
   - Preencha `RAILWAY_RUN_UID=0`: a imagem roda com um usuário sem root, e essa é a configuração documentada pelo
     Railway para gravar num volume.
   - Um serviço com volume roda uma réplica só e tem uma pausa curta no deploy. Aqui isso não atrapalha.
4. Escolha como uma versão nova entra no ar (abaixo).

### Deploy automático ou por tag

- **Automático (mais simples).** Deixe o repositório conectado no Railway: cada push na `main` é construído e entra no
  ar. O CI roda no GitHub ao mesmo tempo, mas o Railway não espera por ele, então um commit quebrado ainda pode entrar
  no ar.
- **Por tag (recomendado).** Nada entra no ar com um push. Enviar uma tag `v*` roda o
  [`deploy.yml`](.github/workflows/deploy.yml), que só publica quando:
  1. o CI inteiro passa no commit da tag (lint, tipos, testes e a busca de segredos do gitleaks), e
  2. a tag aponta para um commit que já está na `main`.

  Configuração, uma vez só:
  1. No Railway, crie um **Project Token** para o ambiente de produção (Project Settings → Tokens).
  2. No GitHub (Settings → Secrets and variables → Actions), crie o segredo `RAILWAY_TOKEN` com esse token e a variável
     `RAILWAY_SERVICE` com o nome do serviço.
  3. No Railway, desconecte o repositório do serviço (Service → Settings → Source); senão, cada push na `main` continua
     publicando sozinho.

  A cada versão:

  ```bash
  git tag v0.2.0
  git push origin v0.2.0
  ```

  Uma verificação que falha para o workflow antes do deploy, e a versão que está no ar continua rodando. Para voltar
  atrás, publique de novo o build anterior em Railway → Deployments, ou abra a execução da tag antiga em GitHub →
  Actions e clique em **Re-run all jobs**.

## Quando algo falha

| Dependência | Circuit breaker | Novas tentativas |
|---|---|---|
| Busca do LinkedIn | Abre depois de 3 falhas, ou na hora com 403/429/999 (na página da vaga, o 403 só conta em duas vagas seguidas). Espera 5 min, dobrando até 60 min, e respeita o `Retry-After` | Nenhuma dentro do ciclo; o próximo ciclo é a nova tentativa |
| Busca da Gupy, do Remotar, do Himalayas, do Workable, da Sólides e do InfoJobs | Igual ao do LinkedIn, abrindo na hora com 403/429; um breaker para cada | Nenhuma; o próximo ciclo é a nova tentativa. Na Sólides, uma sessão expirada é reaberta uma vez |
| Resend | Abre depois de 5 falhas, por 60 s | 3 tentativas em erro de rede, 429 e 5xx. A `Idempotency-Key` deixa repetir sem risco de duplicar |
| Evolution | Abre depois de 5 falhas, por 30 s | 3 tentativas, só quando a requisição não chegou a sair (erro de conexão), em 429 ou em 5xx. Timeout de leitura nunca é repetido, porque a mensagem pode ter ido. Uma resposta que pede espera maior que 30 s passa o aviso para o próximo canal |
| Telegram | Abre depois de 5 falhas, por 30 s | Igual à Evolution |

Antes de enviar pelo WhatsApp, o worker confere `GET /instance/connectionState/<instance>`. Com o celular desconectado,
o aviso vai direto para o próximo canal. O WhatsApp também tem um limite próprio de 6 mensagens por hora; acima disso, o
próximo canal assume.

O Telegram manda um resumo longo em várias mensagens (4096 caracteres cada, sem cortar uma vaga no meio) e depois cada
currículo ajustado. Se qualquer parte falhar, o aviso inteiro conta como falha, e o próximo canal o envia completo: uma
parte repetida no Telegram é melhor que uma vaga ou um currículo perdido.

## Segurança

- **Ninguém consegue chamar este projeto:** ele não abre porta nem tem rota. Toda chamada sai dele (fontes de vagas, IA,
  Resend, Evolution, Telegram), então o que precisa de proteção são as chaves de API nas Variables do Railway. Veja o
  [ADR 0009](docs/adr/0009-sem-porta-de-entrada-e-watchdog-no-lugar-de-health.md).
- **Saúde:** uma thread de watchdog encerra o processo com código 1 quando o loop para por 2 h (com ciclo de 30 min), e
  a política de reinício On Failure do Railway o traz de volta. Não há `/health`: o Railway só o consulta no deploy.
- **Segredos vêm só do ambiente.** O `.env` fica fora do Git, e o `.env.example` não tem nenhum valor secreto.
- **As chaves vão só em headers**, nunca em URL, menos o token do Telegram, que a Bot API recebe na URL. O log do httpx
  fica em WARNING, então as URLs das requisições não são registradas, e um erro que repita o token sai com ele escondido
  (`<bot-token>`).
- **Os logs nunca têm headers nem corpo de requisição.** Emails e telefones saem mascarados (`m***@example.com`,
  `5511*****9999`). Título e empresa da vaga não entram, com uma exceção: o id do Himalayas é `empresa/nome-da-vaga`, como
  no link público dela, e a chave aparece inteira.
- **Dado de vaga não é confiável.** Cada vaga passa por um schema com tamanhos limitados, o texto é escapado no HTML do
  email, e os links são montados a partir do id (na Gupy, mais o subdomínio da empresa, validado).
- **Limites conhecidos das outras fontes:** a mesma vaga publicada em duas fontes chega duas vezes (de propósito, não há
  deduplicação por título e empresa). As vagas do Remotar republicadas da Gupy são puladas. As páginas do Himalayas
  ficam atrás de uma verificação do Cloudflare: abrem no navegador, mas não em scripts. O Workable ordena por
  relevância, então só a página 1 do último dia é lida. Na Sólides, a vaga com letras no id é pulada: nem a página nem
  a descrição dela abrem. No InfoJobs, só a página 1 é lida (20 vagas por termo), e vagas parecidas da mesma empresa, que o
  site junta numa só, não são abertas. Mais fontes gastam mais notas por ciclo na cota da IA.
- **O arquivo de estado guarda só ids de vagas e datas.** Nada de título, empresa ou recrutador. O arquivo do relatório
  diário guarda título, empresa, nota e motivo das vagas enviadas até o relatório sair, e linhas de log já mascaradas.
- **Busca de segredos:** o gitleaks roda no CI (`.github/workflows/ci.yml`) e como hook de pre-commit
  (`pip install pre-commit && pre-commit install`).
- **Sem HTTP de entrada**, então CORS, cookies e autenticação Bearer não se aplicam. Se um dia houver um endpoint, o
  [ADR 0009](docs/adr/0009-sem-porta-de-entrada-e-watchdog-no-lugar-de-health.md) lista o padrão a seguir em cada caso.

## Comandos

| Comando | O que faz |
|---|---|
| `make install` | Cria a `.venv` e instala exatamente o que está no `uv.lock` |
| `make run` | Roda o worker |
| `make check` | ruff (lint e formatação) + mypy (strict) + pytest |
| `make format` | Formata o código com o ruff |
| `make audit` | Procura vulnerabilidades conhecidas nos pacotes do lock |
| `make lock` | Atualiza o `uv.lock` depois de editar o `pyproject.toml` |
| `make upgrade` | Leva cada pacote à versão mais nova aceita |
