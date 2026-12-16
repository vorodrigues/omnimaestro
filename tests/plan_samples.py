"""PLAN.md samples shared by the vault tests."""

VALID_PLAN = """# PLAN — Exemplo

## Patterns

- Código em EN-US.
- Comandos de referência:

```bash
# not a heading: inside a code fence
uv run pytest
```

## Card DAG

CARD-01 → CARD-02 → CARD-03; CARD-03 também depende de CARD-01.

### CARD-01: Fundação do pacote

**Objetivo.** Criar a base.

Depends on:

#### Tasks
- [ ] Criar o pacote
- [ ] Configurar os testes:
  - unidade;
  - integração.

#### Success Criteria
- [ ] `uv run pytest` passa

#### References
- [uv](https://docs.astral.sh/uv/)

### CARD-02: API

Depends on: CARD-01

#### Tasks
- [ ] Expor a API

#### Success Criteria
- [ ] A API responde 200
- [ ] Verificação manual:
  - `GET /` responde;
  - `GET /api` responde.

#### References

### CARD-03: UI

**Depends on:** CARD-01, CARD-02

#### Tasks
- [ ] Renderizar o board

#### Success Criteria
- [ ] O board aparece

#### References
- [Vite](https://vite.dev/guide/)

## Fora de escopo

- Nada.
"""


def replace_once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old
    return text.replace(old, new)
