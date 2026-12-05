# Reauditoria de ceo-orchestration após os ajustes de 4 de dezembro

**8,00/10**, ante 8,33 na rodada anterior do mesmo dia. Foram 4 propriedades aprovadas, 0 parciais, 1 reprovadas e 2 inconclusivas. A nota bruta considera as propriedades exercitadas. P0 aplica teto 5 e P1, teto 7,90. [Comparação das revisões](https://github.com/Canhada-Labs/ceo-orchestration/compare/5b135b650df618c158e4a913a01c9cf9031939c3...37235aa04d7f3b5f7fc4120575fab682ccd4fc7c)

Os 21 controles locais passaram. A CI recuperou as versões Python verificadas na rodada anterior. A falha residual está no profiler.

## Achados e aceites

**P2 · O gate oficial de governança permanece vermelho no SHA.** O passo “Run profile-opus-4-7.py --hook-latency (p95/p99 gate)” falhou. Identificar a causa no runner real, repetir a mesma medição e obter verde no workflow completo.

## Matriz

| Propriedade | Resultado | Observação |
|---|---|---|
| Consultar planos via MCP | passou | 11 passed, 1 warning in 1.22s |
| Consultar debates via MCP | passou | 7 passed in 0.33s |
| Transições de governança | passou | 3 passed, 8 deselected in 3.34s |
| Navegação documental da entrada | passou | 16 links relativos válidos. |
| Workflow dedicado mcp-smoke no SHA | inconclusivo | Não há execução de mcp-smoke registrada nesse SHA. Os cenários MCP locais são pontuados separadamente. |
| Consistência da validação no SHA | falhou | A matriz de Python se recuperou, mas o job opus-4-7-profiler-smoke ainda falha no gate de latência. |
| Instalação com agentes reais em cliente | inconclusivo | Este ensaio examinou o checkout e a CI; requer instalação de homologação. |

[Testes e resultados da CI](_evidencias/ensaios-e-ci.json) · [Links da documentação](_evidencias/inventario-local.json)

O denominador desta rodada exclui o smoke remoto não executado. Contar seu resultado da revisão anterior no SHA atual distorceria a nota.
