# 18. Catálogo central de erros com uma classe só

## Context

Cada canal de aviso escrevia suas próprias frases de erro, e o status da resposta só existia dentro do texto. A mesma
resposta era tratada de um jeito em cada lugar: o 429 era temporário no email e recusa definitiva no WhatsApp, e uma
chave recusada era erro no envio do Telegram e queda na leitura dos comandos. O relatório do dia (BR-023) juntava numa
linha só duas falhas diferentes do mesmo canal.

As classes de `app/errors.py` diziam só "temporário" ou "recusado". Quem lia o log não sabia qual erro era sem
interpretar a frase.

## Decision

Uma classe só, `AppError`, e um catálogo (`CATALOG`) com os erros que cada serviço pode ter, os dois em `app/errors.py`.

- O id do erro é `serviço.tipo` (`whatsapp.not_connected`). É ele que aparece no log e separa as linhas do relatório.
- O erro leva o status, a espera pedida pelo serviço e um detalhe, mascarado dentro da própria classe.
- Um status vira tipo só em `from_status`.
- O tipo diz o que fazer com o erro (`Remedy`): repetir, esperar ou corrigir a configuração. O `match` não tem caso
  padrão, então o mypy recusa um tipo novo sem essa resposta.
- Quem captura um `AppError` trata só os serviços e tipos que conhece; o resto segue como erro inesperado.

Os três canais são os primeiros a usar o catálogo. As fontes e a IA mantêm as classes atuais até migrarem.

## Alternatives

- **Uma classe por status ou por serviço:** o `except` escolhe pelo tipo, mas são dezenas de classes vazias, e cada
  serviço novo traz outras.
- **Um arquivo de erros por serviço:** cada um perto do seu código, mas sem um lugar que mostre todos, e a tradução do
  status volta a se repetir.
- **Manter as classes e acrescentar o status:** a menor mudança, mas o log e o relatório continuam sem um id.

## Trade-offs

- **We gain:** uma lista única do que pode falhar, a mesma resposta tratada igual em todo canal e um id para procurar
  no log.
- **We pay:** `except AppError` pega o erro de qualquer serviço. Quem captura precisa conferir o serviço e o tipo, e o
  mypy não cobra isso.
- **The rejected option would cost:** classes que só existem para dar nome a um número, ou regras de status espalhadas.

## Consequences

- Um erro fora do catálogo é um bug: criar um levanta `KeyError`.
- Um id é contrato: mudar o nome parte em duas a contagem do relatório e quebra a busca no log.
- No canal, no comando e no relatório, o erro de outro serviço vai para o log com o traceback e não para o worker nem
  o canal reserva.
- Rever se a maioria dos erros passar a ter dados próprios, que uma classe só não leva bem.
