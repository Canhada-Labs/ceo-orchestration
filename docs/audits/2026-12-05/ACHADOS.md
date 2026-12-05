# Reauditoria de ceo-orchestration em 05/12/2026

Revisão [`2adaf5efc949`](https://github.com/Canhada-Labs/ceo-orchestration/tree/2adaf5efc949bde21f7f7a807a34baa8665b8d96). Nota **7.14/10** na matriz ampliada. O conjunto de propriedades da rodada anterior isoladamente alcançou 10.00/10. Os dois controles adicionais verificam persistência diante de escrita parcial.

## Retestes

O P2 do profiler de ontem fechou. O workflow de governança e o job de latência passaram no SHA. Cinco testes oficiais de escrita parcial passaram localmente.

Os 21 controles locais de consulta de planos, debates e transições passaram. A execução dedicada do smoke MCP nesse SHA e a instalação com agentes reais em cliente continuam inconclusivas. [Testes e CI](_evidencias/ensaios-e-ci.json)

## Achados confirmados

**CEO-05-01 · P2.** Cabeçalho incompleto deixa o primeiro evento confirmado em um spool inválido. Repetir a escrita curta no primeiro cabeçalho. Confirmar apenas após gravar o cabeçalho completo e reler o evento após reabertura.

**CEO-05-02 · P2.** A escrita parcial do journal perde a sequência forense do evento. Depois de um flush parcial e retry, reler begin e commit uma única vez para o mesmo evento e validar todas as linhas JSONL.

O controle de disco normal registrou os envelopes begin e commit. O primeiro cenário de falha forneceu uma escrita curta durante a criação do cabeçalho. O segundo exercitou uma escrita curta durante o flush do journal e repetiu o flush com o disco normal. O resultado público deixou apenas commit legível. Foram usados um diretório temporário e um evento sintético. [Resultado independente](_evidencias/spool.json) · [Repetir localmente](_evidencias/spool_probe.py)

A nota concede um ponto por propriedade aprovada, meio por parcial e exclui as inconclusivas do denominador. [Matriz completa](NOTA.json)
