# Bellion-MCPDaVinci-FREE

Bridge MCP (Model Context Protocol) que conecta o Claude Code ao **DaVinci
Resolve** — incluindo a edição **FREE**, que bloqueia scripting externo.
Expõe timeline, media pool, títulos, markers, transform e render como tools
MCP, pra editar vídeo dentro do Resolve conversando com o Claude.

## Como funciona

Dois caminhos de execução, transparentes pras tools:

1. **External** (Resolve **Studio**): `resolve-bridge/server.py` conecta
   direto via `DaVinciResolveScript`, lazy + auto-reconnect por chamada.
2. **Runner interno** (Resolve **FREE**): a FREE bloqueia scripting externo
   (`scriptapp()` retorna `None` sempre). Um script rodado DE DENTRO do
   Resolve (`bellion_runner.py`, via Workspace → Scripts → Bellion Runner)
   faz long-poll no servidor e executa as mesmas operações in-process.

A lógica de cada operação mora em `resolve-bridge/resolve_ops.py` — fonte
única pros dois caminhos.

## Requisitos

- **DaVinci Resolve** instalado (Studio ou FREE) — testado no 21.0
- **Python 3.10+** (no Windows, use o launcher `py -3`; o alias `python` da
  Microsoft Store quebra os imports)
- **ffmpeg** no PATH (usado pela op `cut_silences`)
- **Claude Code** com suporte a MCP (`.mcp.json`)

## Setup

### 1. Instalar dependências

```bash
py -3 -m pip install -r resolve-bridge/requirements.txt
```

### 2. Rodar o servidor

```bash
py -3 resolve-bridge/server.py
```

Sobe em `http://127.0.0.1:3316/mcp` (porta configurável via env
`BELLION_RESOLVE_PORT`). Deixe rodando em background enquanto usa o Claude
Code.

### 3. Na edição FREE: instalar e rodar o Bellion Runner

A FREE não aceita conexão externa — o Resolve precisa rodar o script por
dentro:

1. Copie `resolve-bridge/bellion_runner.py` para:
   ```
   %APPDATA%\Blackmagic Design\DaVinci Resolve\Support\Fusion\Scripts\Utility\
   ```
2. Abra o Resolve com um **projeto aberto**.
3. Menu **Workspace → Scripts → bellion_runner** (ou o nome do arquivo).
4. Ele fica rodando em long-poll — não feche a aba/console que abrir.

Na **Studio**, esse passo não é necessário (conexão externa funciona direto,
desde que `Preferences → System → General → External scripting using` esteja
em `Local`).

### 4. Conectar o Claude Code

Copie `.mcp.json.example` para `.mcp.json` na raiz do seu projeto (ajuste a
porta se mudou):

```json
{
  "mcpServers": {
    "davinci-free": {
      "type": "http",
      "url": "http://127.0.0.1:3316/mcp"
    }
  }
}
```

Rode `/mcp` no Claude Code pra conectar (ou reconectar depois de reiniciar o
servidor). Teste com a tool `get_project_info`.

## Tools disponíveis

`get_project_info` · `list_timelines` · `create_timeline` ·
`duplicate_timeline` · `get_timeline_items` · `set_current_bin` ·
`import_media` · `append_to_timeline` · `place_clip` · `add_text_title` ·
`set_transform` · `retime_clip` · `add_marker` · `set_lut` · `delete_range` ·
`cut_silences` · `import_fcpxml` · `render`

Detalhes de cada uma (parâmetros, limitações conhecidas da FREE) estão no
docstring de cada função em `resolve-bridge/resolve_ops.py` e no
`resolve-bridge/server.py`.

## Limitações conhecidas (Resolve FREE)

Ver `docs/resolve-api-notes.md` para o histórico completo de gotchas
validados ao vivo. Resumo:

- **HEVC não decodifica no Windows** — transcode pra H.264 antes de importar.
- **`SplitClip` não existe na FREE** — `delete_range`/`cut_silences` degradam
  (cut_silences reconstrói em timeline nova: modo `rebuild`).
- **Duração de título (`Text+`) não é controlável via API** — depende da
  preferência de UI (Project Settings → Editing → Standard → Still/Titles
  Duration), que não persiste de forma confiável entre inserções. Sempre
  reler a duração real do clipe inserido antes de posicionar o próximo.
- **`ImportTimelineFromFile` (FCPXML)** retorna `None` na FREE — pendente de
  investigação.
- **Velocidade de clip (retime) não é controlável via API — nem Studio, nem
  free.** `retime_clip` contorna gerando o clip já retimado via ffmpeg e
  substituindo na timeline (não é um efeito nativo do Resolve).
- Scripting externo (`dvr.scriptapp`) é **Studio-only** — na FREE, sempre
  passa pelo runner interno.
