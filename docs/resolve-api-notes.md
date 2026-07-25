# Resolve Scripting API — notas do spike (SPEC-05)

> Bridge: `resolve-bridge/server.py` (FastMCP, streamable HTTP `:3316/mcp`,
> health em `/health`). Gerenciado pelo Process Manager (serviço `resolve-bridge`).
> Dep: `pip install mcp` (já presente na máquina). Python via launcher `py -3`
> (o alias `python` da Microsoft Store quebra — mesma classe do fix do yt-dlp).

## ⚠️ Edição FREE: external scripting é Studio-only (descoberto 2026-07-19)

`dvr.scriptapp("Resolve")` retorna `None` SEMPRE na edição free (testado no
21.0 com `System.Scripting.Mode` 0/1/2 no config.dat e via `fuscript`) — o
external scripting é feature do Studio. A free só roda scripts pelo menu
Workspace → Scripts / Console.

**Solução (dois caminhos, transparentes pras tools MCP):**
1. **External** (Studio): scriptapp direto, lazy + auto-reconnect (código original).
2. **Runner interno** (free): `resolve-bridge/bellion_runner.py` é instalado em
   `%APPDATA%\Blackmagic Design\DaVinci Resolve\Support\Fusion\Scripts\Utility\Bellion Runner.py`
   e rodado DE DENTRO do Resolve (Workspace → Scripts → Bellion Runner, com
   projeto aberto). Ele faz long-poll em `:3316/runner/poll` e executa as ops
   in-process, devolvendo em `/runner/result`.

A lógica das ops mora em `resolve_ops.py` (fonte única pros dois caminhos);
as tools do server são `async` com `asyncio.to_thread` — obrigatório, senão o
wait do job bloqueia o event loop e o runner nunca consegue fazer poll
(deadlock comprovado no plumbing test). `/health` reporta
`mode: external | runner | disconnected`.

## Conexão

- Import de `DaVinciResolveScript` via caminhos padrão (`%PROGRAMDATA%\Blackmagic
  Design\...\Scripting\Modules`) ou env `RESOLVE_SCRIPT_API`.
- `dvr.scriptapp("Resolve")` retorna `None` com o app fechado → toda tool
  responde erro claro com instrução (validado ✅). Reconexão é lazy por chamada
  com probe `GetProductName()` — Resolve reaberto = tools voltam sozinhas.
- Requisito no Resolve: Preferences → System → General →
  **External scripting using = Local**.

## Free vs Studio (mapeamento de limitações)

| Recurso | Free | Studio |
|---|---|---|
| Scripting API externo (este bridge) | ✅ (desde 18.x) | ✅ |
| Media Pool import / timelines / markers / razor | ✅ | ✅ |
| `SetLUT` em clip | ✅ (LUTs .cube) | ✅ |
| `LoadBurnInPreset` | ❌ Studio-only | ✅ |
| Render queue via API | ✅ formatos básicos | ✅ + codecs Studio (H.264 10-bit, etc.) |
| Noise reduction / Magic Mask via API | ❌ | ✅ |
| Resolução > 4K UHD no render | ❌ | ✅ |

> Validação AO VIVO pendente (exige Resolve aberto — usuário): marcador,
> import de mídia, corte real, `cut_silences` ponta a ponta e roundtrip
> Bellion → FCPXML → `import_fcpxml` → refinamento via chat.

## Tools v1 (espelham a SPEC-05)

`get_project_info` · `list_timelines` · `create_timeline {name}` ·
`duplicate_timeline {source,new_name}` (template-safe) · `get_timeline_items` ·
`import_media {paths}` · `append_to_timeline {clip_names}` ·
`place_clip {clip_name,record_sec,track_index,media_type}` (SFX/b-roll em
track+timecode exatos; track é auto-criada) ·
`set_transform {clip_name,zoom,pan,tilt,rotation,opacity}` (punch-in/EFX básico;
occurrence varre V1→Vn na ordem) ·
`add_marker {frame,color,note}` · `set_lut {clip_name,lut_path}` ·
`delete_range {tc_in,tc_out,track_type,ripple}` (razor+delete; free degrada) ·
`cut_silences {threshold_db,min_silence_sec}` (fluxo assinatura; free =
mode rebuild → timeline "<nome> — sem silêncios") ·
`import_fcpxml {path}` (conecta com o export da SPEC-03/04; ⚠️ falhando na free) ·
`render {preset,out_dir}` ·
`set_current_bin {name,create}` (bin ativo do Media Pool — timelines/imports
subsequentes caem dentro) ·
`add_text_title {text,duration_sec,record_sec,track_index}` (título Text+;
ver gotcha de duração abaixo — `duration_sec` é best-effort, não garantido)

## Gotchas conhecidos (E2E ao vivo 2026-07-19, Resolve 21 FREE)

- **HEVC não decodifica na free (Windows)** — `AppendToTimeline` de um .mp4
  HEVC entra SÓ com áudio (video track vazia, sem erro!). Transcodar pra H.264
  antes. Foi a causa do "append fantasma" no E2E.
- **`SplitClip` NÃO existe no 21 free** → `delete_range` degrada (só clips
  100% dentro do range). `cut_silences` tem fallback free: `mode: "rebuild"` —
  cria timeline "<nome> — sem silêncios" com subclips
  `{mediaPoolItem, startFrame, endFrame}` dos trechos falados (validado ao
  vivo: 10 silêncios → 11 segmentos v+a em sincronia).
- **fusionscript: método ausente vira atributo `None`** — `hasattr()` retorna
  True e a chamada dá `'NoneType' object is not callable`. Sempre checar
  `callable(getattr(obj, "Metodo", None))`.
- **Runners zumbis**: re-rodar o Bellion Runner no menu cria uma 2ª instância;
  a antiga fica com handle morto do Resolve e rouba jobs (falha na hora, sem
  efeito colateral). Mitigado: runner atual faz poll com `gen=2` e o bridge
  quarentena polls sem gen quando um gen2 está ativo. Zumbis morrem quando o
  Resolve fecha.
- `ImportTimelineFromFile` (FCPXML) retornou None nas 2 variantes testadas na
  free — investigar (pode ser limitação da free ou detalhe de formato).
- `AppendToTimeline` fora da página Edit: o op agora força `OpenPage("edit")`
  + `SetCurrentTimeline` antes de anexar.
- `SplitClip`/`DeleteClips` existem a partir do Resolve 19 **Studio** — em
  versões antigas/free `delete_range` degrada (retorna nota no payload).
- `AddMarker` usa frame RELATIVO ao início da timeline (a API interna usa
  absoluto com `GetStartFrame()` — o bridge converte).
- FastMCP no Python 3.10: anotações `list[str]` quebram a introspecção
  (`issubclass` em GenericAlias) — usar `typing.List`; sem anotação de retorno
  (pydantic 2.10 x mcp).

## Gotchas — títulos Text+ (2026-07-25, `add_text_title`)

- **`Text+` é Fusion Title, não Generator**: `Timeline.InsertGeneratorIntoTimeline("Text+")`
  falha silenciosamente (retorna False). O método certo é
  `Timeline.InsertFusionTitleIntoTimeline("Text+")`.
- **Texto**: `item.GetFusionCompByIndex(1)` → acha a tool com `.ID == "TextPlus"`
  em `comp.GetToolList()` → `tool.SetInput("StyledText", texto)`. `SetInput`
  pode retornar falsy mesmo quando funciona — sempre confirma lendo de volta
  com `GetInput("StyledText")` antes de decidir se falhou.
- **Duração do título NÃO é controlável via API nesta versão** (21 free):
  sem `SplitClip`, `TimelineItem.SetProperty` não aceita `"Duration"`/`"End"`,
  e nenhuma chave de settings (`timelineStillDuration` e variantes) existe em
  `Project.GetSetting()`/`Timeline.GetSetting()`. A duração vem 100% da
  preferência de UI (Project Settings → Editing → Standard → Still/Titles
  Duration) — e essa preferência **não persistiu** entre inserts sucessivos
  no teste ao vivo (voltou pro default de 5s/150f mesmo após ajustar e salvar
  na UI). Tratar `duration_sec` como best-effort; sempre reler a duração REAL
  do item inserido (`new_item.GetDuration()`) antes de posicionar o próximo
  clip — nunca assumir a duração pedida.
- **`id()` de objetos fusionscript não é estável entre chamadas** — usar
  `GetItemListInTrack` duas vezes e comparar por `id()` pra achar "o item
  novo" (diff de identidade) pega o item ERRADO (proxies são recriados a
  cada chamada). Comparar por `GetStart() == target_frame` em vez disso.
- **`place_clip`/`AppendToTimeline` com `recordFrame` colidindo com um clip
  existente NÃO sobrescreve nem falha — ele "escapa" pra depois do clip que
  colide**, silenciosamente truncando o clip novo pela frente (perde os
  primeiros N frames do conteúdo pedido) sem erro nenhum. Isso é PERIGOSO:
  parece ter funcionado (retorna ok) mas o conteúdo vem cortado errado.
  Mitigação: sempre colocar o próximo clip usando o `endFrame` REAL do item
  anterior (lido via `get_timeline_items`), nunca uma posição assumida a
  partir da duração pedida.
- **Silêncio real vs gaps de palavra do Whisper**: os timestamps de palavra
  do Whisper marcam início/fim de fala, mas não capturam com precisão o
  silêncio acústico real (respiração, ruído de fundo). Pra garantir um teto
  de silêncio (ex.: "não mais que 30 frames"), rodar `ffmpeg -af
  silencedetect=noise=-30dB:d=0.05 -f null -` no arquivo fonte e cruzar os
  intervalos reais com os pontos de corte escolhidos — não confiar só nos
  gaps entre palavras do whisper.
- **Trabalhar numa timeline só**: pra ajustes iterativos (corrigir corte,
  duração, silêncio), usar `delete_range` + `place_clip` na MESMA timeline
  em vez de criar `v2`/`v3`/`Final` a cada rodada — polui o bin e o projeto.

## Gotchas — velocidade de clip (2026-07-25, `retime_clip`)

- **Resolve não expõe retime (mudança de velocidade) via API — nem Studio,
  nem free.** Conferido no README oficial da Scripting API: a lista completa
  de chaves aceitas por `TimelineItem.SetProperty` não tem nenhuma de
  velocidade/retime (só existe uma chave `"Speed"` que é de uma feature
  totalmente diferente, geração de voz por IA). Mudar velocidade é ação
  exclusiva de UI (botão direito → Change Clip Speed / Retime Controls).
  Solução: `retime_clip` gera o clip já retimado via ffmpeg (fora do Resolve)
  e importa/substitui na timeline — não é uma limitação da free, é da API
  inteira.
- **`-ss`/`-t` DEPOIS do `-i` interage mal com `setpts`**: como opções de
  output, o trim é aplicado APÓS o filtro que rescala o tempo — o resultado
  é um arquivo vazio/quebrado (poucos bytes, "No filtered frames for output
  stream"). Sempre colocar `-ss`/`-t` ANTES do `-i` (seek de input, aplicado
  no tempo ORIGINAL, antes do `setpts`).
- **`-r` (frame rate) EXPLÍCITO é obrigatório na saída do ffmpeg**: sem isso,
  o libx264 recalcula uma frame rate própria a partir do `setpts` (num teste
  real, um fonte 30fps virou ~25fps na saída) — dessincroniza o cálculo de
  `endFrame` (que assume a fps original) na hora de recolocar o clip na
  timeline, resultando em duração errada (clip ficou mais longo que o
  esperado). Sempre `-r {src_fps}` no comando.
- **`atempo` só aceita 0.5–2.0 por instância** — pra fatores fora desse range
  (retime extremo), encadear múltiplas instâncias (`atempo=2.0,atempo=1.3`
  etc.) — implementado em `_atempo_chain()`.
- **Validar arquivo de saída por TAMANHO, não só existência**: `os.path.isfile()`
  retorna True mesmo pra um arquivo de 261 bytes corrompido (ffmpeg retornou
  exit 0 mesmo com stream vazio) — checar `os.path.getsize() > threshold`
  também antes de seguir pro import.
