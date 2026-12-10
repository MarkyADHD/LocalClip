# AGENTS.md — ChasingFMONEYs

> Fork pessoal de uso próprio. Base: `MarkyADHD/LocalClip` @ `01ef066`
> ("Desktop app 1.6.3"). Licença: **AGPL-3.0 — mantida, sem exceção.**
> Dono/usuário: Leonardinho (`hypewalk99-hub`). Uso: só ele, no PC dele.
> Não distribuir, não comercializar, não oferecer pela rede para terceiros.
> Se um dia isso mudar, o fonte completo, com as mudanças, tem que ser
> publicado sob AGPL-3.0 — é a regra da licença, não uma decisão deste arquivo.

## 1. O que é este repo — e o que ele não é

ChasingFMONEYs é o **editor + clipper pessoal** do Leonardinho. Ele pega
VODs longas de GTA RP em PT-BR (2–4 h, YouTube primeiro) e transforma em
clipes verticais 9:16 e em long-form editável, no PC dele, sem assinatura,
sem watermark de plano free e sem depender do CapCut.

Ele **não é** o `chasingfucknmoneyvideos`. Esse outro repo é o pipeline
S1–S7 (percepção, narrativa, Shorts, corte, verificação, entrega, CTR).
Os dois são projetos separados, com licenças diferentes, e **código de um
nunca é copiado para dentro do outro**. Eles conversam por arquivos e por
API, nunca por cópia de código:

- `chasingfucknmoneyvideos` → ChasingFMONEYs: VOD, transcript com
  word-timestamps, `chat_signal.json`, `story_map.json`, `shorts_plan.json`,
  EDL/OTIO, `signal_tensor` 1 Hz.
- ChasingFMONEYs → `chasingfucknmoneyvideos`: clipes aprovados, cortes
  editados, títulos/hooks, decisão humana (aprovado/rejeitado), retenção
  observada quando houver.

Se uma integração exigir código novo, ele é escrito do zero no repo que
recebe a função, com arquitetura e nomes próprios.

## 2. Hardware e setup — o PC manda, não o contrário

- Windows 11, PC do Leonardinho. **AMD Radeon RX 6750 XT (RDNA2).**
- Encoder: `h264_amf` primeiro, `libx264` de fallback. **Sem NVENC e sem
  CUDA por padrão** — a placa não tem. NVENC só onde o hardware existir,
  nunca assumido. AV1 encode não existe nesta placa.
- Sem Docker no uso diário. O app roda como no upstream:
  `LocalClip.cmd` / `LocalClip.ps1` baixa Postgres portátil (porta 5433) e
  Redis (porta 6380) para a pasta de estado, sobe backend (`:8000`),
  worker ARQ e frontend (`:3107`, `http://localhost:3107`).
  `docker-compose.yml` existe só para desenvolvimento em outras plataformas.
- Python 3.11+, `uv`, ffmpeg no PATH, Node/pnpm para o frontend.
- Áudio: loudness alvo **-14 LUFS**, um volume fixo por clipe com limiter.
  Não inventar outro alvo sem medir retenção no canal.
- Idioma do produto: **PT-BR**. Interface, prompts, léxico de chat
  (`kkkk`, `CLIPA`, `QUE ISSO`, `MEU DEUS`), gatilho falado "clipa" e
  títulos/hooks são em PT-BR. Léxico em inglês (`KEKW`, `LUL`, `Pog`) e em
  chinês (`666`, `哈哈`) **não** é sinal em PT-BR — o sinal é sameness +
  quantidade de chatters únicos, o léxico é por canal e fica no preset.

## 3. Estrutura

- `backend/`: FastAPI + worker ARQ (`src/api`, `src/services`,
  `src/repositories`, `src/workers`, `src/media/`).
  - `backend/src/ai.py`: escolha de clipes, rerank comparativo.
  - `backend/src/highlights.py`, `backend/src/twitch.py`,
    `backend/src/youtube_utils.py`: sinais (chat, reações, download).
  - `backend/src/media/`: transcrição, legendas, timeline, reframe,
    facecam, ffmpeg, diarização, auto-blur.
- `frontend/`: Next.js 15 (`src/app`, `src/components`, `src/lib`,
  `prisma/`). Biblioteca, página da task, editor de clipe, editor
  multitrack de projeto.
- Raiz: `docker-compose.yml`, `init.sql`, `.env.example`, `start.sh`,
  `LocalClip.cmd` / `LocalClip.ps1` (launcher), `LICENSE`, `NOTICE`.

## 4. Comandos

Uso diário (Windows):
- `LocalClip.cmd` — sobe tudo e abre `http://localhost:3107`.
- `Close LocalClip.cmd` — para tudo.

Desenvolvimento:
- `docker-compose up -d --build` / `docker-compose logs -f` /
  `docker-compose down` — só para dev.
- Frontend: `cd frontend && pnpm install --frozen-lockfile`,
  `pnpm run dev`, `pnpm run build && pnpm run start`, `pnpm run lint`.
- Backend: `cd backend && uv sync`,
  `uv run uvicorn src.main:app --reload --port 8000`,
  `uv run arq src.workers.tasks.WorkerSettings`.
- Testes: `make check` (lint + TypeScript), `make test` (backend +
  frontend; integração de backend precisa de Postgres dedicado),
  `make test-e2e` (smoke com banco), `cd frontend && pnpm run test:polish`.
- Smoke manual: criar task, processar clipes, abrir a página da task,
  abrir o editor, renderizar um clipe e conferir o mp4 real — nunca
  aceitar "funciona" só por log.

## 5. Estilo de código

- **Sem limite rígido de linhas por arquivo.** Um módulo cresce quando a
  coesão exigir, com uma só responsabilidade clara, testes nos caminhos
  principais e documentação no cabeçalho. Quebra só quando ficar difícil
  de testar ou revisar. Ler arquivo inteiro quando precisar entender o
  contexto — não ler pela metade por causa de limite antigo.
- Python: 4 espaços, type hints onde fizer sentido, `snake_case`.
- TypeScript/React: 2 espaços, `PascalCase` em componentes, `camelCase`
  em variáveis/funções, App Router (`app/.../page.tsx`, `route.ts`),
  alias `@/*`.
- Lint: ESLint do frontend (`frontend/eslint.config.mjs`).
- Commits: `type(scope): resumo curto`, um commit por mudança lógica
  (ex.: `feat(editor): permitir +30s sem re-render total`).
- PR/commit no fork pessoal: o que mudou e por quê, impacto em env/
  migração, print/GIF se for UI, como foi verificado manualmente.
- Testes perto do código ou em `tests/`: `test_*.py`, `*.test.ts[x]`.

## 6. Regras de produto — o que é prioridade aqui

1. **YouTube primeiro.** VOD do YouTube, chat replay do YouTube,
   upload de arquivo. Twitch/Kick ficam como entrada secundária — o
   chat da Twitch já existe no upstream, mas o canal do Leonardinho é
   YouTube e o `chat_signal.json` do pipeline dele é a fonte de verdade.
2. **PT-BR GTA RP, não stream genérico em inglês.** Prompts de escolha
   de clipe miram fails, clutch, reação, chat explodindo, callback de
   arco — não tutorial. Gatilho falado "clipa" sempre gera clipe de
   ~45 s antes dele, depois do rerank, e nunca é deduplicado para fora
   pelo chat_peak.
3. **Editor próprio, não CapCut.** O editor de clipe (timeline,
   dividir/mesclar, regenerar, layouts de facecam, legendas palavra por
   palavra, corrigir palavra com clique, +30 s, find more) e o editor
   multitrack são o coração do repo. Nova função de edição entra aqui,
   não num app externo.
4. **Não re-renderizar para corrigir plano.** Storyboard/beat-sheet
   (hook, beats, in/out com word-timestamps, título, texto na tela,
   payoff) é aprovado antes do render caro. Render só depois do sim.
5. **Hook + payoff como par, não momento isolado.** Pontuar o par
   `(hook_t, payoff_t, distância, promise-match, custo de setup)` e
   gravar o par nos metadados do clipe. Preferir o par em que o hook
   *é* o payoff movido para a frente, com o setup replayado depois.
6. **Chat como sinal calibrado, não contagem fixa.** Baseline por
   mediana móvel, janelas de 10 s, threshold 3× (2× em chat quieto,
   5× em chat rápido), mínimo de 5 mensagens de 3 chatters únicos,
   sameness/copypasta, backdate como parâmetro calibrado (começar em
   20 s e registrar o lag real por clipe aceito), filtros de raid/spam/
   bots/`!comandos`, merge em 60–90 s, teto de 5–10 clipes por stream.
7. **Qualidade se prova com job real.** Nada é "100% funcionando" sem
   rodar numa VOD real do canal e sem golden set. Teste sintético não
   fecha validação.
8. **Preset versionado que aprende.** Estilo, legendas, fórmulas de
   hook, templates de título, léxico de chat e safe zones vivem num
   arquivo de preset versionado. Depois de cada correção manual, gravar
   a correção como regra + exemplo (ruim → bom) com o ID do job. Isso
   é o bake-in — é processo, não só código.

## 7. Limpeza — o que sai, o que fica, o que fica desligado

Este fork é de **uso pessoal, um usuário, local**. Tudo que só faz
sentido para produto SaaS, conta na nuvem ou venda sai. A limpeza é
em fases, porque parte desse código está ligada por import — apagar
o arquivo sem refatorar quem importa quebra o app. Nenhuma fase apaga
arquivo sem antes tirar o import e o uso.

### 7.1 FICA (núcleo)
- Clipper + rerank + rede de segurança (`ai.py`, `highlights.py`,
  `clip_service.py`, `task_service.py` sem a parte de billing/email).
- Editor de clipe e editor multitrack (`clip_editor.py`,
  `editor_document.py`, `project_document.py`, `editor_service.py`,
  `project_service.py`, `frontend/src/components/editor/`,
  `frontend/src/components/project/`).
- Transcrição local faster-whisper, VAD, reações (riso/grito),
  diarização por clipe, facecam, legendas, reframe, ffmpeg
  (`media/transcription.py`, `media/reactions.py`,
  `media/diarization.py`, `media/captions.py`, `media/reframing.py`,
  `media/ffmpeg.py`, `media/stream_layouts.py`).
- Chat replay, download por yt-dlp, YouTube utils (`twitch.py` só
  como fonte de chat/download — ver 7.3).
- Biblioteca, tasks, find more, +30 s, taste
  (`taste.py`, `clip_cleanup.py`).
- Auto-blur opcional, desligável por config (`media/auto_blur.py`) —
  fica, porque é proteção de conteúdo, não venda.
- Postgres + Redis portáteis via launcher Windows, `init.sql`,
  migrações em `backend/src/migrations/sql/`.

### 7.2 SAI — Fase 2 (refatorar import, depois apagar)
Cobrança, conta na nuvem, afiliado e e-mail transacional. Nada disso
é usado por um usuário local, e nada disso pode ficar ligado:
- `backend/src/api/routes/billing.py`
- `backend/src/services/billing_service.py`
- `backend/src/services/email_service.py`
- `backend/src/services/affiliate_email_service.py`
- `backend/src/services/api_key_email_service.py`
- `backend/src/services/password_reset_email_service.py`
- `backend/src/services/subscription_email_service.py`
- `backend/src/services/task_completion_email_service.py`
- `backend/src/api/routes/account.py` — só a parte de e-mail/afiliado/
  reset por e-mail; login local, se existir, fica sem e-mail.
- `backend/src/api/routes/api_keys.py` — só a parte de e-mail de
  criação de chave.
- `frontend/src/components/billing/` (toda a pasta)
- `frontend/src/lib/billing-plans.ts`, `frontend/src/lib/stripe.ts`,
  `frontend/src/lib/start-upgrade.ts`, `frontend/src/hooks/use-billing-summary.ts`
- `frontend/src/components/subscription-cancel-banner.tsx`
- `frontend/src/server/affiliates.ts`, `frontend/src/server/account-deletion.ts`
  (só se for parte de conta na nuvem — conferir antes de apagar)
- `frontend/src/app/api/tasks/billing-summary/route.ts`
- Usos em `backend/src/api/routes/tasks.py`, `backend/src/api/routes/media.py`,
  `backend/src/services/task_service.py` e `backend/src/main.py`
  (registro do router de billing): trocar `assert_can_create_task` /
  `get_usage_summary` por "sem limite local" e remover os imports.
- Chaves e configs de Stripe/SES no `.env.example` e em `config.py`.

### 7.3 SAI / DESLIGA — Fase 3 (avaliar uso real antes)
- Downloaders pagos de YouTube: `backend/src/apify_youtube_downloader.py`,
  `backend/src/oxylabs_youtube_downloader.py`,
  `backend/src/videoscale_youtube_downloader.py` — yt-dlp local é o
  caminho; só manter um deles se o yt-dlp falhar num caso real e
  documentado, com a chave fora do repo.
- AssemblyAI: `ASSEMBLY_AI_API_KEY` em `config.py` / `runtime_settings.py` /
  `admin.py` — transcrição já é local (faster-whisper). Remover a chave
  e o caminho se nada mais usar.
- Login Twitch com Client-ID fixo no código: não reutilizar esse
  Client-ID fora deste repo e não copiar para o
  `chasingfucknmoneyvideos`. Se o login Twitch não for usado, desligar
  a rota e deixar só o download/chat replay por URL.
- Kick: só manter se houver VOD real de Kick para clipar; senão,
  desligar a entrada e deixar o código parado documentado como fora
  de escopo.
- `desktop/` — conferir se é só atalho/empacotamento Windows; se não
  for usado no launcher atual, documentar ou remover.
- `docs/` (2,2 MB) — manter só o que descreve o uso atual; apagar
  doc de SaaS/billing/onboarding de conta.

### 7.4 NÃO MEXER / NÃO APAGAR
- `LICENSE` (AGPL-3.0), `NOTICE`, `README.md` (adaptar, não apagar —
  registrar a origem e o fork).
- `.env.example` — manter como template, sem segredo real.
- `init.sql` e migrações — só mudar com migração nova, nunca editar
  a migração aplicada.
- Arquivos de marca/assets do upstream (`assets/`) — não usar a marca
  "LocalClip" como produto próprio; renomear o produto no fork e
  deixar a atribuição.

## 8. Segurança e segredos

- Nunca commitar segredo real: chave de LLM, token Twitch/YouTube,
  `.env`, `client_secret*.json`, banco, mídia de VOD. Usar
  `.env.example` como template.
- Chave de LLM: usar modelo local (Ollama / LM Studio / llama.cpp)
  primeiro; chave hospedada só se o usuário pedir, e fora do repo.
- Não copiar o Client-ID fixo da Twitch, nem nenhuma chave, para o
  `chasingfucknmoneyvideos` ou para qualquer outro repo.
- `localhost` apenas. Nada neste repo é oferecido pela rede para
  terceiros — é a condição do uso pessoal sob AGPL.
- Antes de apagar qualquer arquivo da seção 7.2/7.3, rodar `make test`
  e o smoke manual (criar task → processar → editor → render). Se
  quebrar, reverter o commit.

## 9. Integração com chasingfucknmoneyvideos (contrato, não código)

- Formatos de troca: `chat_signal.json` (1 Hz, chatters únicos),
  `shorts_plan.json` (com `rerank_report`, `clipa_forced`,
  `safety_net`), `story_map.json` (com `open_threads` e, quando
  existir, livro de entidades), EDL/OTIO.
- O pipeline S1–S7 continua sendo a fonte de verdade de narrativa;
  este repo é a fonte de verdade de edição/render de clipe.
- Dúvida de onde uma função mora? Se é "o que cortar e por quê",
  vai para o pipeline. Se é "como editar/renderizar o corte",
  vem para cá.

## 10. O que fazer primeiro (ordem)

1. Este AGENTS.md — feito. É a regra nova, e substitui o
   `AGENTS.md` do upstream para este fork.
2. Fase 2 — billing/e-mail/Stripe: refatorar imports, apagar os
   arquivos da seção 7.2, rodar `make test` + smoke.
3. PT-BR + YouTube primeiro: interface, prompts, léxico, gatilho
   "clipa", chat replay do YouTube como sinal.
4. Fase 3 — downloaders pagos, AssemblyAI, Twitch login, Kick.
5. Integração por arquivos com o pipeline (seção 9) e preset
   versionado com bake-in.
6. Só depois: editor multitrack novo, funções novas de edição.

_Não prometer "100%" sem job real. Não copiar código AGPL para fora
deste fork. Não distribuir._
