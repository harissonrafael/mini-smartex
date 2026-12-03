---
name: commit
description: Faz o commit SOMENTE do que está staged, com mensagem no padrão do projeto (título curto + lista do que mudou em cada arquivo). Use sempre que o usuário pedir para commitar ("faça o commit", "gere o commit", "commita", /commit), e também para refazer a mensagem do último commit.
---

# Commit do mini-SMARTEX

## Regras

1. **Commit só do que está staged.** Nunca rode `git add`, `git commit -a` nem `git commit <arquivos>`. O que está fora do stage fica fora do commit, mesmo que tenha sido Claude quem alterou. Se houver mudanças fora do stage, avise numa linha quais arquivos ficaram de fora.
2. **Stage vazio:** não commite. Diga que não há nada staged e liste o que está modificado (`git status --short`), perguntando o que entra.
3. **Leia o diff antes de escrever:** `git diff --cached --stat` e `git diff --cached`. A mensagem descreve o que está no diff, não o que foi conversado.
4. **Sem push.** Só faça push se o usuário pedir.
5. **Refazer a mensagem do último commit** ("refaça o commit", "corrija a mensagem"): use `git commit --amend -F -` só se o commit ainda não foi enviado (`git status -sb` mostra `ahead`). O stage precisa estar vazio, ou o amend levaria junto o que está nele; se não estiver, pergunte antes. Se o commit já foi enviado, não faça amend: avise e pergunte.
6. Não use `--no-verify`. Se um hook falhar, mostre o erro e corrija a causa.

## Padrão da mensagem

Antes de escrever, confira os últimos commits (`git log -5 --format='--- %h%n%B'`) para seguir o estilo atual.

- **Título:** `<tipo>: <resumo>` em português, minúsculo depois dos dois-pontos, sem ponto final, até ~72 caracteres.
  - `feat`: funcionalidade nova ou mudança de comportamento
  - `fix`: correção de bug
  - `test`: só testes
  - `refactor`: mudança de estrutura sem mudar comportamento
  - `docs`: só documentação (`docs: atualizações nas documentações` quando for só README/docs, sem corpo)
- **Corpo** (exceto em `docs` simples): linha em branco depois do título e uma lista com um item por arquivo ou área, na ordem: código (`src/`), CLI, testes, README, configuração (`pyproject.toml`, `.gitignore`).
  - Formato: `- arquivo.py: o que mudou e, quando não for óbvio, por quê`
  - Nome do arquivo sem o caminho para `src/mini_smartex/*.py`; `tests/test_x.py` com o caminho; `tests:` quando o item cobre vários arquivos de teste.
  - Linhas de até ~72 caracteres; a continuação do item recua 2 espaços.
  - Cite nomes de funções, classes e opções de linha de comando (`--status`) como aparecem no código, sem crases.
  - O item de testes diz **o que** os testes cobrem, não quantos são.
  - O item do README diz qual seção mudou (ex.: "seção de atividades de 25/11").
- **Rodapé:** as linhas de atribuição que o sistema indicar para commits (ex.: `Co-Authored-By: ...`), depois de uma linha em branco.

### Exemplo

```
feat: status periódico do coletor sem precisar encerrá-lo

- coletor.py: tarefa relatar, ao lado do produtor e do consumidor, que
  a cada --status s (padrão 60, 0 desliga) loga os contadores com o
  total e a diferença do período, a ocupação da fila e o estado da
  conexão
- resiliencia.py: Reconectador.situacao com o tempo fora, as tentativas
  falhas e quanto falta para a próxima tentativa
- tests: linha com total e diferença, status no log durante a coleta e
  situação do leitor e do reconectador
- README: parágrafo sobre o status periódico na seção de 25/11
- .gitignore: dados*/ no lugar de dados/

Co-Authored-By: ...
```

## Como commitar

Passe a mensagem por heredoc, para não quebrar acentos nem quebras de linha:

```bash
git commit -F - <<'EOF'
<título>

<corpo>

<rodapé>
EOF
```

Depois mostre `git log --oneline -3` e `git status --short`. Na resposta, informe o hash, o título, os arquivos incluídos, o que ficou fora do stage e que não houve push.
