# linkedin-api — escopo

O que o projeto é, o que fica de fora e como uma mudança entra. As regras de negócio estão no
[CONTEXT.md](CONTEXT.md); as decisões difíceis de desfazer, com alternativas e custos, em [docs/adr/](docs/adr/);
como configurar e rodar, no [README.md](README.md).

## O que é

Um worker de um processo só que, para as buscas configuradas, detecta vaga nova em fontes públicas, dá a cada uma
uma nota contra o currículo de quem usa e avisa as que valem a candidatura, com um currículo ajustado à vaga.
Quem usa lê o aviso e se candidata por conta própria.

## Dentro do escopo

- **Ler vagas** de fontes públicas, sem chave, login nem cookie: LinkedIn (busca `jobs-guest`), Gupy, Remotar,
  Himalayas, Workable (ADR 0002, ADR 0007), Sólides (ADR 0016) e InfoJobs (ADR 0017). Quem usa desliga as que não quer por variável
  (CONTEXT.md, BR-025).
- **Dar nota** de 0 a 100 a cada vaga nova com uma IA, e descartar as que não valem o aviso (ADR 0012).
- **Ajustar o currículo** à vaga: PDF para as fontes que pedem arquivo, texto dos campos para a Gupy (ADR 0008),
  inclusive na vaga do LinkedIn que se candidata lá (ADR 0013), para a Sólides (ADR 0016) e para o InfoJobs (CONTEXT.md, BR-027).
- **Traduzir o currículo ajustado** para o idioma da vaga, quando ele não é o do YAML (ADR 0011).
- **Avisar** por email (Resend), WhatsApp (Evolution) ou Telegram (Bot API), com principal e reserva (ADR 0006).
- **Resumo** das vagas dos últimos 7 dias no boot e a cada 6 horas, e **comandos** no Telegram (`/resumo`, `/vagas`, `/status`).
- **Relatório diário** opcional em PDF, com as vagas enviadas e as falhas do dia, para `ADMIN_EMAIL_TO` (ADR 0014).
- **Lembrar o que já foi tratado**, em memória ou num arquivo (ADR 0004).

## Fora do escopo

Cada item tem a condição em que ele voltaria a ser discutido.

| Fora | Por quê | Volta se |
|---|---|---|
| Candidatar-se a vagas | a candidatura é de quem usa; automatizar viola os termos das fontes | nunca |
| Login ou cookie em qualquer fonte | foi o que levou os casos de scraping do LinkedIn ao processo, e põe a conta de quem usa em risco | nunca |
| Porta de entrada: API REST, painel, webhook, WebSocket, `/health` | o worker não precisa receber nada, e cada porta é superfície de ataque (ADR 0009) | uma fonte passar a oferecer push, ou surgir painel ao vivo ou outro sistema que consuma os eventos |
| Banco de dados e vários usuários | um usuário, uma réplica, só ids e datas para guardar (ADR 0004) | houver mais de um usuário |
| Confirmação de leitura ou entrega | exige os webhooks de status do Resend ou da Evolution, que pedem uma porta | a entrega precisar ser auditada |
| WhatsApp pela Cloud API oficial | pede template aprovado e custa por mensagem | o WhatsApp precisar ser confiável |
| Deduplicar a mesma vaga entre fontes | descartado; a repetição é um limite aceito | a repetição virar ruído frequente |
| Comandos além de `/resumo`, `/vagas` e `/status` (pausar, botões, texto livre) | não pedidos | alguém pedir |
| Servidor MCP para consultar vagas | o `/vagas` já cobre a consulta, e um MCP remoto abriria uma porta | a consulta precisar sair do Telegram |

## Regras que toda mudança respeita

- **Sem custo fixo.** Fontes públicas, plano grátis da IA e dos canais. Algo pago só entra com um ADR.
- **Dados mínimos.** O estado guarda só `fonte:id` e a data (e, com o relatório diário, título, empresa, nota e
  motivo das vagas enviadas, até o relatório sair, e linhas de log já mascaradas); o bloco `contato` do currículo
  nunca vai para a IA;
  log sem segredo, sem corpo e com email e telefone mascarados (`AGENTS.md`, princípio 4).
- **Dado de fonte e de IA é dado não confiável.** Passa por schema com limite de tamanho antes de qualquer uso; o
  link é montado pelo id.
- **Um destino por canal.** O worker manda vaga só para `EMAIL_TO`, `WHATSAPP_TO` e `TELEGRAM_CHAT_ID`, o relatório
  diário e o aviso de fonte caída só para `ADMIN_EMAIL_TO`, quando preenchida, e não lê contatos.
- **Vaga não se perde.** Ela só vira vista depois que um canal aceitou o aviso (CONTEXT.md, BR-003).

## Limites aceitos

- O worker não controla quanto tempo a fonte leva para mostrar a vaga na busca; o aviso sai no ciclo seguinte.
- Ler a busca pública viola os termos do LinkedIn (User Agreement §8.2) e pode levar a bloqueio do IP: o risco é de
  quem roda o worker (ADR 0002). O InfoJobs também proíbe a leitura automática, com o mesmo risco (ADR 0017). As outras fontes também são páginas ou JSON não oficiais, menos o
  Himalayas e a Sólides; todas podem mudar sem aviso.
- Robô em número comum de WhatsApp viola os termos do WhatsApp; o risco cai, mas não some, com um número dedicado
  que fala só com o próprio dono.
- Um aviso pode chegar duas vezes (principal com timeout e reserva que funcionou, ou a mesma vaga em duas fontes).
- A nota varia alguns pontos entre execuções e entre modelos.

## Critérios de aceite

Valem para qualquer mudança: o que já está aqui continua verdadeiro depois dela.

- **Boot**
  - Sem um canal completo, ou sem `LLM_API_KEY` e currículo, o worker encerra com erro listando só nomes de variáveis.
  - Sem `WORKPLACE_ONSITE_IN` (vazia vale, e é nunca), o worker encerra com erro dizendo como preencher.
  - Com uma cidade sem estado, ou que não existe no estado, o worker encerra com erro dizendo qual. Com o IBGE fora do
    ar, ele sobe com um aviso.
  - O primeiro ciclo de cada busca não envia nada (baseline).
  - O resumo sai no boot, antes do primeiro ciclo, e a vaga que ele não tratou continua valendo para os próximos.
- **Nota e envio**
  - Vaga abaixo de 50, fora do modelo de trabalho escolhido ou encerrada não chega em canal nenhum.
  - Vaga 50+ chega com as duas notas e com o currículo ajustado (o texto dos campos, numa vaga da
    Gupy, da Sólides ou do InfoJobs, com o nome do site na mensagem). Se o ajuste falhar, chega com o currículo padrão e
    o aviso da falha.
  - Vaga do LinkedIn com candidatura externa achada na Gupy chega com o texto da Gupy e o link de lá; não achada, ou
    com a Gupy fora, chega com o PDF.
  - Vaga 50+ em outro idioma chega com o anexo nesse idioma, ou no idioma do YAML com "Tradução indisponível".
  - Com o principal fora (breaker aberto, ou WhatsApp sem `open`), o aviso chega pela reserva no mesmo ciclo.
  - Com todos os canais fora, nada é marcado, e o próximo ciclo reenvia.
  - Com `STATE_FILE`, um restart não reenvia vaga já avisada, e a busca que estava atrasada continua a se recuperar.
- **Fontes**
  - Cada vaga mostra a fonte no fim da linha, e o link abre a vaga certa.
  - Sem nenhuma variável `SOURCE_*`, as sete fontes são lidas. Com uma em `false`, ela não recebe requisição no ciclo,
    no resumo nem no `/vagas`; com todas em `false`, o worker encerra com erro no boot.
  - Todas as fontes ligadas são lidas em todo ciclo, ao mesmo tempo; com o LinkedIn cheio de vagas, o resumo e o `/vagas`
    ainda trazem as das outras.
  - Uma fonte que bloqueia no meio ainda tem todas as buscas lidas em poucos ciclos, e a vaga publicada durante o
    bloqueio chega quando a busca volta (até 24 horas).
  - Uma fonte falhando por 1 hora gera um aviso só dela, e as outras seguem avisando.
  - Na Gupy, na Sólides e no InfoJobs, só chegam vagas do `JOB_LOCATION` (ou sem local).
  - Na Sólides, uma sessão expirada não perde a leitura, e a nota usa a descrição completa da vaga.
  - No InfoJobs, a vaga fora do local, com termo do NOT no título, antiga ou já vista não tem a página aberta, e a que saiu
    do ar é descartada.
- **Telegram**
  - Com só `TELEGRAM_BOT_TOKEN` e `TELEGRAM_CHAT_ID`, o worker sobe e o aviso chega.
  - Título com `<`, `&` ou `'` chega intacto; um aviso acima de 4096 caracteres chega inteiro, em várias mensagens.
  - Mensagem de outro chat não roda nada nem recebe resposta.
  - Com o robô bloqueado ou o token revogado, o aviso sai pela reserva.
- **Relatório diário**
  - Sem `ADMIN_EMAIL_TO`, nenhuma tarefa, contagem ou arquivo a mais existe, e o aviso de fonte caída vai pelos canais
    das vagas; com ela, vai só para esse email.
  - Com ela, o PDF do dia anterior chega depois da meia-noite de Brasília, com zeros num dia parado.
  - Com o Resend fora, os avisos de vaga seguem, e o relatório sai quando ele voltar.
  - Com `STATE_FILE`, um deploy no meio do dia não zera a contagem.
- **Segredos e dados**
  - Nenhum valor de segredo aparece em log, nem o token do Telegram nos erros.
  - Pelo log dá para saber o serviço, as vagas entregues e as pendentes (`fonte:id`, com a causa), a fonte que caiu e onde
    um bloqueio veio. Título e empresa não aparecem, fora o id do Himalayas, que os contém.
  - Com `STATE_FILE` e sem o arquivo, há um aviso no boot; sem `STATE_FILE`, nenhum.
  - O estado gravado contém só ids e datas; o do relatório, as vagas enviadas do dia (sem
    currículo), apagadas depois do envio, e linhas de log mascaradas.

## Como manter estes documentos

- **Este arquivo** diz o que o projeto faz e não faz. Mudou o escopo (entrou uma fonte, um canal, um comando, saiu
  um item da tabela de fora): ele muda na mesma alteração.
- **Regra de negócio** (nota mínima, o que é descartado, o que vai na mensagem) vai para o [CONTEXT.md](CONTEXT.md),
  com o motivo e o arquivo que a aplica.
- **Decisão difícil de desfazer, com alternativas reais,** vira um ADR novo em [docs/adr/](docs/adr/) (critérios no
  ADR 0001). ADR aceito não é editado: um novo o substitui.
- **Sem datas e sem histórico.** Os documentos descrevem como o projeto é agora; o histórico fica no Git.
- **Sem nomes de pessoas.** O repositório é público: as regras falam do projeto e de "quem usa".
- **Fatos de fora com a origem.** O que foi visto numa fonte leva o link ou o nome do campo; o que é inferido diz
  que é.
