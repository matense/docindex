# Neon V2 — Release Notes (Blocks 1–6 + 8)

- **Data:** 2026-12-03
- **Branch de trabalho:** `feat/neon-block1-11-12` (nome histórico; cobre os Blocos 1–6 e 8)
- **Base do merge:** `main` em `b385d90f` ("fix(ai): allow private LAN provider URLs…")
- **Merge:** `--no-ff` para o `main` (reversível num só commit)
- **Tags:** `pre-merge-neon-v2-20261203` (tip do `main` antes do merge) e
  `post-merge-neon-v2-20261203` (estado final, inclui estas notas)
- **Push:** ainda NÃO feito (ordem pendente)
- **Verificação:** suite completa verde + `ruff` limpo no resultado do merge

## Bloco 1 — Segurança, sync e performance

- **SSRF fail-closed (app/routes/ai.py, settings):** o AI pode ligar-se a qualquer
  URL nas AI Settings (sem gate de admin-LAN), com re-check de SSRF no momento
  do request; metadata/link-local continuam bloqueados.
- **Paths sincronizados fail-closed (file_service/sync):** poda de dirs com symlink,
  replace de tmp no mesmo dir, guards para drives no trash + limpeza de órfãos
  cross-DB.
- **Whiteboards/gitsync:** throttle de versões + save lock, locks por repo.
- **Automation:** nós `notebook.*` respeitam `ai_hidden`/`ai_lock`.
- **Perf (sync/index/search):** batch lookups, defer de texto bulk, checkpoints
  de cancelamento; `numpy` + `exec gunicorn` no Docker.

## Bloco 2 — Chat full-page

- Paridade full-page (`#aip-summarize`, chips funcionais, sidebar live).
- `user_message_id` persistido no send + ordem live do footer.
- Bridges reais de 1 clique para Notebooks e Dashboards (clipboard stubs
  substituídos por popovers/API).

## Bloco 3 — Notebooks + AI

- Serialização de células estruturadas para contexto da AI.
- Autosave thin (payloads leves, tail de histórico no servidor).
- Plot-as-Chart (output pyrun como célula chart).
- **Veto do utilizador respeitado:** sem Split view lado-a-lado; layout
  horizontal mantido.

## Bloco 4 — Tables V2

- Mount SPA-safe do viewer (`window.TablesViewer` + loader inline `?v=3`),
  hidratação de rows do servidor, `currentFile`, refresh live via
  `table_changed` com teardown no unmount.
- `save_table_document` com throttle de 60 s (o chamador detém o `file_lock`,
  não-reentrante); read-modify-write com lock em `cell_api` + 2 tools de AI;
  short-circuit de writes idênticos; refresh data-orig.
- Página hub `list.html` (grupos por drive/pasta, modal New Table com
  blank + import CSV/TSV/XLSX, modal organize) + `POST /m/tables/create`.
- Grelha spreadsheet: gutter, sort por clique, schema pills, +Row/+Column,
  Export CSV, delete de row com confirm; endpoints `POST /row`, `/column`,
  `GET /rows` ordenados, `GET /export.csv`.
- Pins `?v` bumped (tables.js v4, style.css v21).
- **Fix pós-merge (c78a87bc):** teste `test_tables_index_describes_viewer`
  era flaky — "T2" aparecia em tokens CSRF base64 aleatórios; assertion agora
  ignora meta CSRF + scripts.

## Bloco 5 — Dashboards V2

- **5.1:** `_settle_run` em 3 fases (admit com lock → executa SEM lock →
  settle com guarda `runId`); `_settle_stream_card` None-safe + `run_id` nos
  16 call sites. Elimina deadlock worker-thread e stalls de 30 s em saves.
- **5.2:** merge otimista no save do Builder (`merge_run_owned` + union por
  checksum base) + `currentFile` no dashboard; lista com delete (confirm com
  inventário via `delete-info`; delete é soft-delete/trash) + rename inline.
- **5.3:** editor visual de variáveis no Builder (linhas nome+default,
  add/rename/delete com validação, contagem de uso por card). Ruling: o "push
  (x,y)" do plano não se aplica — o grid é flow por ordem DOM (só `w`/`h`),
  overlap é estruturalmente impossível; resize snapa via `snapW`/`clampN`.
- Pins: dashboard.js 38→39, dashboard.css 15→16.

## Bloco 6 — Automation V2

- **6.1:** popover Event Trigger na toolbar (`fa-bolt`): tipo de evento
  (any/uploaded/synced), scope de drive, filtro de pasta, glob de ficheiros;
  persiste em `workflow.trigger_event` via `POST /save` (validação de forma +
  ownership da drive; `null` limpa). Scheduler propaga o nome do evento aos
  candidatos e filtra por `rule.event`.
- **6.2:** Cancel do inspector reverte de verdade (snapshot `initialConfig`);
  undo/redo de 30 passos (commits pós-mudança, move com debounce, `Ctrl+Z/Y`
  com guarda em inputs); dirty guard `beforeunload` + "Unsaved changes •"
  em âmbar; removidos `return`s inalcançáveis (tools, nodes) e
  `utcnow()`→`now(UTC)` (comparação é no SQL, seguro).
- Pins: automation.js v3→v5, automation.css v7→v8.

## Bloco 8 — Command palette + backlinks/grafo

- **8.1:** paleta universal `Ctrl+K`/`Cmd+K` em `base.html` + `main.js`
  (tabs All/Files/Actions/Drives, navegação por teclado, `/api/search` com
  debounce + `/api/drives`): novo notebook/tabela/dashboard/workflow, "Ask AI
  about current file", "Switch Drive", "Toggle Light / Dark Theme".
  Pin main.js v1→v2.
- **8.2:** `app/services/backlinks_service.py` (novo): `get_backlinks` varre
  notebooks (células `file://ID`), dashboards (attachments, artefactos,
  prompts de cards), workflows (`file_id` em nós + `schedule_file_id`) e
  chats (contexto + mensagens); `build_knowledge_graph` junta links
  explícitos ficheiro→ficheiro, arestas `tag:<tag>` e vizinhos semânticos.
  `GET /file/<id>/backlinks` + `GET /api/knowledge-graph`; painel
  "Referenced by" na file view (lazy, espelho do painel Similar).
- Testes novos em `tests/test_next_level.py`.
- **Deliberadamente omitido:** `GET /api/command-palette` (o plano listava-o,
  mas seria um endpoint morto — a paleta usa `/api/search` + `/api/drives`).

## Adiado / fora de âmbito (por ordem do utilizador)

- **Bloco 7 (FastAPI hybrid):** saltado — custo alto, ganho incerto.
- **"Other Pages" do Neon V2:** adiado.
- **39 achados UNVERIFIED:** descartados por ordem ("esquece os unverified").
- Branch `feat/neon-block1-11-12` mantida após o merge (não apagada).

## Commits incluídos (22)

```
b2616ce2 fix(security): fail-closed synced paths, prune symlinked sync dirs, same-dir replace tmp
44366c5b fix(security): request-time SSRF re-check on AI backend URLs
73ad2d82 fix(automation): notebook nodes honor ai_hidden/ai_lock guards
445e4a5f fix(whiteboards, gitsync): version throttle + save lock, per-repo lock
83f5efe7 fix(sync, index, drive): trashed-drive guards and orphan cleanup
579c3a1a perf(sync, index, search): batch lookups, defer bulk text, cancel checkpoints
13ed3965 feat(chat): full-page parity - summarize, wired chips, live sidebar
ccb8c8dc feat(chat): persisted user_message_id on send, live footer order
d9d3e675 feat(chat): real 1-click bridges to notebooks and dashboards
ed4914d0 feat(notebooks, ai): serialize structured cells for AI context
311886aa perf(notebooks): thin autosave payloads, server-kept history tail
85891a88 feat(notebooks): plot pyrun output as chart cell
fb1d8e40 feat(tables): SPA-safe viewer mount with hydrated edits
91e4879b feat(tables): locked edits with throttled versions, hub page, spreadsheet ergonomics
4a440bab fix(dashboards): release run lock during card execution, guard stale stream settles
4290eacb feat(dashboards): list hover delete with inventory confirm, inline rename
e5d21bf2 feat(dashboards): visual variables editor in Builder, collision-free grid note
4d3ac9df feat(automation): event trigger popover in toolbar with save wiring
fe2afddb feat(automation): inspector revert on Cancel, 30-step canvas undo-redo, dirty guard
c78a87bc fix(tests): de-flake tables hub T2 assertion against random CSRF tokens
6f7a23b8 feat(shell): universal Ctrl+K command palette with files, actions and drives
197b54db feat(graph): file backlinks panel plus knowledge-graph API
```

## Rollback

- Reverter o merge: `git reset --hard pre-merge-neon-v2-20261203`
  (só local; nada foi para o remoto).
- Ver o estado final: `git show post-merge-neon-v2-20261203 --stat`.
