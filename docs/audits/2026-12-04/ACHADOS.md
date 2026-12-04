# Auditoria de governança de ceo-orchestration em 04/12/2026

**8,33/10**, com 0 P0, 0 P1, 1 P2 e 0 P3. O corte foi `5b135b650df618c158e4a913a01c9cf9031939c3`. A nota mede as seis propriedades locais ou verificáveis por CI abaixo. Não houve referência comparável na rodada de 30/11.

**GOV-01 · P2 · Gates com falha no mesmo commit.** O gate agendado de governança falhou na matriz Python 3.9, 3.10, 3.11, 3.12 e 3.14 e no smoke de profiler. A execução de cobertura examinada também falhou. Os 21 testes de aceitação selecionados localmente passaram. O SHA não tem aceite integral consistente nesses gates. Para encerrar, classificar o primeiro erro de cada job, corrigir código ou configuração conforme a origem e demonstrar uma execução completa da mesma matriz. A verificação local desta auditoria cobre consultas, transições e documentação. [Metadados dos jobs e etapas](_evidencias/ci-falhas.json). [Execução 47290886929](https://github.com/Canhada-Labs/ceo-orchestration/actions/runs/47290886929) · [Execução 47287403878](https://github.com/Canhada-Labs/ceo-orchestration/actions/runs/47287403878).

| Propriedade | Resultado | Prova |
|---|---|---|
| Ler planos, critérios de aceite e dependências via MCP | passou | 11 testes locais |
| Consultar estado do debate via MCP | passou | 7 testes locais |
| Transições de plano e critérios de aprovação | passou | 3 cenários locais |
| Navegação documental da entrada | passou | 16 destinos relativos do README presentes |
| Smoke MCP da revisão no GitHub | passou | https://github.com/Canhada-Labs/ceo-orchestration/actions/runs/47322836456 |
| Execução confiável dos gates selecionados no SHA | falhou | ci-falhas.json |
| Ciclo de governança com agentes reais em uma instalação de cliente | inconclusivo | Os testes usam dados e chamadas locais; a implantação externa não foi observada |

Para repetir, use o checkout fixado, Python 3.12 e pytest; execute os comandos abaixo a partir da raiz. [Planos](_evidencias/test_mcp_plan_status.log) · [Debates](_evidencias/test_mcp_debate_status.log) · [Transições](_evidencias/governance.log) · [Inventário](_evidencias/inventario-local.json).

```bash
python -m pytest -q --override-ini addopts= tests/integration/test_mcp_plan_status.py
python -m pytest -q --override-ini addopts= tests/integration/test_mcp_debate_status.py
python -m pytest -q --override-ini addopts= tests/integration/test_governance_flow.py -k 'plan_draft_to_reviewed or plan_draft_to_done or plan_reviewed_to_done'
```

A revisão inclui a saída sanitizada dos testes e o estado dos workflows acessíveis. Uma falha de CI identifica uma pendência de validação. Atribuir o erro a um defeito de produto específico exige reproduzir o passo que falhou.
