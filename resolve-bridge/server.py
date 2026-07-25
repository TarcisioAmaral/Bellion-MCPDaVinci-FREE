"""Bellion — DaVinci Resolve Bridge (SPEC-05).

MCP server (streamable HTTP, port 3316) que traduz tools pra API de scripting
do DaVinci Resolve. Dois caminhos de execução, transparentes pras tools:

  1. EXTERNAL (Resolve STUDIO): conecta direto via DaVinciResolveScript —
     lazy + auto-reconnect por chamada.
  2. RUNNER (edição FREE): a free bloqueia scripting externo, então um script
     interno (bellion_runner.py, rodado via Workspace → Scripts → Bellion Runner
     dentro do Resolve) faz long-poll em /runner/poll e executa as mesmas ops
     in-process. As tools enfileiram jobs e esperam o resultado.

A lógica das operações mora em resolve_ops.py (fonte única pros dois caminhos).

Run:  py -3 resolve-bridge/server.py       (managed by the Bellion Process Manager)
Deps: pip install mcp                       (official MCP SDK / FastMCP)
"""
from __future__ import annotations

import asyncio
import json
import os
import queue
import sys
import threading
import time
import uuid
from typing import Any, List, Optional

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:  # pragma: no cover
    print("[resolve-bridge] dependência ausente: pip install mcp", file=sys.stderr)
    sys.exit(1)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import resolve_ops

PORT = int(os.environ.get("BELLION_RESOLVE_PORT", "3316"))

mcp = FastMCP("bellion-resolve", host="127.0.0.1", port=PORT)

# ── caminho 1: conexão external (Studio) ─────────────────────────────────────
_resolve = None
_ext_fail_until = 0.0  # scriptapp pode PENDURAR (IPC) — após falha, não retenta por 10s


def _script_module_paths() -> list[str]:
    paths = []
    if os.environ.get("RESOLVE_SCRIPT_API"):
        paths.append(os.path.join(os.environ["RESOLVE_SCRIPT_API"], "Modules"))
    if sys.platform == "win32":
        progdata = os.environ.get("PROGRAMDATA", r"C:\ProgramData")
        paths.append(os.path.join(progdata, "Blackmagic Design", "DaVinci Resolve",
                                  "Support", "Developer", "Scripting", "Modules"))
    elif sys.platform == "darwin":
        paths.append("/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules")
    else:
        paths.append("/opt/resolve/Developer/Scripting/Modules")
    return paths


def get_resolve():
    """Connect (or reconnect) to the running Resolve instance (Studio only)."""
    global _resolve, _ext_fail_until
    if _resolve is not None:
        try:  # cheap liveness probe — API object dies silently when Resolve closes
            _resolve.GetProductName()
            return _resolve
        except Exception:
            _resolve = None
    if time.time() < _ext_fail_until:
        raise RuntimeError("Scripting externo indisponível (edição FREE ou Resolve fechado).")
    for p in _script_module_paths():
        if os.path.isdir(p) and p not in sys.path:
            sys.path.append(p)
    try:
        import DaVinciResolveScript as dvr  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "API de scripting do Resolve não encontrada. Instale o DaVinci Resolve "
            "e/ou aponte RESOLVE_SCRIPT_API pros módulos de scripting."
        ) from exc
    # pessimista: marca indisponível ANTES — se scriptapp pendurar (IPC), as
    # próximas chamadas caem direto no runner em vez de empilhar threads
    _ext_fail_until = time.time() + 10
    resolve = dvr.scriptapp("Resolve")
    if resolve is None:
        raise RuntimeError(
            "Scripting externo indisponível — Resolve fechado, ou edição FREE "
            "(external scripting é Studio-only)."
        )
    _ext_fail_until = 0.0
    _resolve = resolve
    return resolve


# ── caminho 2: runner interno (edição FREE) ──────────────────────────────────
RUNNER_STALE_SEC = 40  # runner faz poll a cada <=25s; acima disso, considera morto

_jobs: "queue.Queue[dict]" = queue.Queue()
_results: dict = {}          # id -> {"event": threading.Event, "payload": dict|None}
_results_lock = threading.Lock()
_runner_last_poll = 0.0
_gen2_last_poll = 0.0  # runners re-rodados viram zumbis; gen>=2 tem prioridade


def runner_active() -> bool:
    return (time.time() - _runner_last_poll) < RUNNER_STALE_SEC


def _run_via_runner(op: str, args: dict, timeout: float):
    job_id = uuid.uuid4().hex
    ev = threading.Event()
    with _results_lock:
        _results[job_id] = {"event": ev, "payload": None}
    _jobs.put({"id": job_id, "op": op, "args": args})
    try:
        if not ev.wait(timeout):
            raise RuntimeError(f"Runner não respondeu em {int(timeout)}s (op {op}). "
                               "O script Bellion Runner ainda está rodando no Resolve?")
        with _results_lock:
            payload = _results[job_id]["payload"]
    finally:
        with _results_lock:
            _results.pop(job_id, None)
    if not payload.get("ok"):
        raise RuntimeError(payload.get("error") or f"op {op} falhou no runner")
    return payload.get("data")


def _execute(op: str, args: dict, timeout: float = 300.0):
    """External (Studio) primeiro; senão runner interno (free); senão erro claro."""
    try:
        resolve = get_resolve()
    except RuntimeError as ext_err:
        if runner_active():
            return _run_via_runner(op, args, timeout)
        raise RuntimeError(
            f"{ext_err} Na edição FREE: abra um projeto no Resolve e rode "
            "Workspace → Scripts → Bellion Runner pra ativar a ponte interna."
        ) from None
    return resolve_ops.OPS[op](resolve, **args)


def _ok(data: Any):
    return json.dumps(data, ensure_ascii=False, default=str)


# ── Tools v1 ─────────────────────────────────────────────────────────────────
@mcp.tool()
async def get_project_info():
    """Info do projeto aberto no Resolve: nome, fps, timelines, timeline ativa."""
    return _ok(await asyncio.to_thread(_execute, "get_project_info", {}))


@mcp.tool()
async def list_timelines():
    """Lista as timelines do projeto aberto."""
    return _ok(await asyncio.to_thread(_execute, "list_timelines", {}))


@mcp.tool()
async def get_timeline_items(timeline: Optional[str] = None, track_type: str = "video"):
    """Itens (clips) da timeline: nome, track, start/end/duração em frames."""
    return _ok(await asyncio.to_thread(_execute, "get_timeline_items", {"timeline": timeline, "track_type": track_type}))


@mcp.tool()
async def set_current_bin(name: str, create: bool = True):
    """Define o bin ativo do Media Pool (cria se não existir). Timelines e
    imports subsequentes caem dentro dele."""
    return _ok(await asyncio.to_thread(_execute, "set_current_bin", {"name": name, "create": create}))


@mcp.tool()
async def add_text_title(text: str, duration_sec: float = 3.0, record_sec: Optional[float] = None,
                         timeline: Optional[str] = None, track_index: int = 1):
    """Insere um título Text+ na timeline com texto e duração customizados.
    record_sec=None -> anexa no fim da track (após o último item)."""
    return _ok(await asyncio.to_thread(_execute, "add_text_title", {
        "text": text, "duration_sec": duration_sec, "record_sec": record_sec,
        "timeline": timeline, "track_index": track_index}))


@mcp.tool()
async def create_timeline(name: str):
    """Cria uma timeline vazia no projeto e torna ela a atual."""
    return _ok(await asyncio.to_thread(_execute, "create_timeline", {"name": name}))


@mcp.tool()
async def import_media(paths: List[str]):
    """Importa arquivos de mídia (paths absolutos) pro Media Pool do projeto."""
    return _ok(await asyncio.to_thread(_execute, "import_media", {"paths": paths}))


@mcp.tool()
async def append_to_timeline(clip_names: List[str], timeline: Optional[str] = None):
    """Anexa clips do Media Pool (por nome, incluindo bins) ao fim da timeline ativa."""
    return _ok(await asyncio.to_thread(_execute, "append_to_timeline", {"clip_names": clip_names, "timeline": timeline}))


@mcp.tool()
async def place_clip(clip_name: str, record_sec: float, track_index: int = 2,
                     timeline: Optional[str] = None, duration_sec: Optional[float] = None,
                     source_in_sec: float = 0.0, media_type: Optional[str] = None):
    """Posiciona um clip do Media Pool em track+timecode exatos (SFX/b-roll).
    media_type: None=video+audio | "video" | "audio". track_index: V2=2, V3=3 (ou A2=2 com audio)."""
    return _ok(await asyncio.to_thread(_execute, "place_clip", {
        "clip_name": clip_name, "record_sec": record_sec, "track_index": track_index,
        "timeline": timeline, "duration_sec": duration_sec,
        "source_in_sec": source_in_sec, "media_type": media_type}))


@mcp.tool()
async def set_transform(clip_name: str, timeline: Optional[str] = None, occurrence: int = 1,
                        zoom: Optional[float] = None, pan: Optional[float] = None,
                        tilt: Optional[float] = None, rotation: Optional[float] = None,
                        opacity: Optional[float] = None):
    """Transform de um clip de vídeo da timeline: zoom (1.0=100%), pan/tilt (px),
    rotation (graus), opacity (0-100). Punch-ins e EFX básicos."""
    return _ok(await asyncio.to_thread(_execute, "set_transform", {
        "clip_name": clip_name, "timeline": timeline, "occurrence": occurrence,
        "zoom": zoom, "pan": pan, "tilt": tilt, "rotation": rotation, "opacity": opacity}))


@mcp.tool()
async def retime_clip(clip_name: str, speed_percent: float, timeline: Optional[str] = None,
                      occurrence: int = 1, out_dir: Optional[str] = None):
    """Muda a velocidade de um clip via ffmpeg (Resolve não expõe retime por API).
    speed_percent: 100=normal, 125=25% mais rápido, 50=metade da velocidade.
    Renderiza um arquivo novo, importa e SUBSTITUI o clip na timeline na mesma posição."""
    return _ok(await asyncio.to_thread(_execute, "retime_clip", {
        "clip_name": clip_name, "speed_percent": speed_percent, "timeline": timeline,
        "occurrence": occurrence, "out_dir": out_dir}, timeout=1800.0))


@mcp.tool()
async def duplicate_timeline(source: Optional[str] = None, new_name: Optional[str] = None):
    """Duplica uma timeline (edição template-safe: preserva o modelo, edita a cópia)."""
    return _ok(await asyncio.to_thread(_execute, "duplicate_timeline", {
        "source": source, "new_name": new_name}))


@mcp.tool()
async def add_marker(frame: int, color: str = "Blue", note: str = "", timeline: Optional[str] = None):
    """Adiciona um marcador na timeline (frame relativo ao início da timeline)."""
    return _ok(await asyncio.to_thread(_execute, "add_marker", {"frame": frame, "color": color, "note": note,
                                       "timeline": timeline}))


@mcp.tool()
async def set_lut(clip_name: str, lut_path: str, timeline: Optional[str] = None):
    """Aplica um LUT (path .cube absoluto) a um clip da timeline pelo nome."""
    return _ok(await asyncio.to_thread(_execute, "set_lut", {"clip_name": clip_name, "lut_path": lut_path,
                                    "timeline": timeline}))


@mcp.tool()
async def import_fcpxml(path: str, timeline_name: Optional[str] = None):
    """Importa uma timeline FCPXML (ex.: export do Bellion Edit) pro projeto."""
    return _ok(await asyncio.to_thread(_execute, "import_fcpxml", {"path": path, "timeline_name": timeline_name}))


@mcp.tool()
async def delete_range(tc_in: float, tc_out: float, timeline: Optional[str] = None,
                 track_type: str = "all", ripple: bool = True):
    """Remove o trecho [tc_in, tc_out] em SEGUNDOS dos clips da timeline
    (razor nas bordas + delete do miolo). track_type: "all" (video+audio,
    default — evita dessincronizar), "video" ou "audio". ripple=True fecha o
    buraco. Base do fluxo 'corta os silêncios'."""
    return _ok(await asyncio.to_thread(_execute, "delete_range", {"tc_in": tc_in, "tc_out": tc_out,
                                         "timeline": timeline, "track_type": track_type,
                                         "ripple": ripple}))


@mcp.tool()
async def cut_silences(threshold_db: float = -26.0, min_silence_sec: float = 0.4,
                 timeline: Optional[str] = None):
    """Fluxo assinatura: detecta silêncios no áudio do 1º clip da timeline
    (ffmpeg silencedetect) e remove cada trecho via delete_range (ripple)."""
    return _ok(await asyncio.to_thread(_execute, "cut_silences", {"threshold_db": threshold_db,
                                         "min_silence_sec": min_silence_sec,
                                         "timeline": timeline}, timeout=1800.0))


@mcp.tool()
async def render(preset: Optional[str] = None, out_dir: Optional[str] = None,
           timeline: Optional[str] = None):
    """Renderiza a timeline ativa (preset opcional; out_dir default = Videos)."""
    return _ok(await asyncio.to_thread(_execute, "render", {"preset": preset, "out_dir": out_dir,
                                   "timeline": timeline}))


# ── HTTP: runner channel + health ────────────────────────────────────────────
try:
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response

    @mcp.custom_route("/runner/poll", methods=["GET"])
    async def runner_poll(request: Request) -> Response:  # type: ignore
        """Long-poll do runner interno: devolve o próximo job ou 204."""
        global _runner_last_poll, _gen2_last_poll
        gen = int(request.query_params.get("gen", "1") or 1)
        if gen >= 2:
            _gen2_last_poll = time.time()
        elif time.time() - _gen2_last_poll < 60:
            # runner legado (provável zumbi de execução anterior) com um gen2
            # ativo por perto: quarentena — nunca recebe jobs
            return Response(status_code=204)
        _runner_last_poll = time.time()
        wait = min(float(request.query_params.get("wait", "25")), 25.0)
        try:
            job = await asyncio.to_thread(_jobs.get, True, wait)
        except queue.Empty:
            _runner_last_poll = time.time()
            return Response(status_code=204)
        _runner_last_poll = time.time()
        return JSONResponse(job)

    @mcp.custom_route("/runner/result", methods=["POST"])
    async def runner_result(request: Request) -> JSONResponse:  # type: ignore
        global _runner_last_poll
        _runner_last_poll = time.time()
        body = await request.json()
        job_id = body.get("id")
        with _results_lock:
            slot = _results.get(job_id)
            if slot is not None:
                slot["payload"] = body
                slot["event"].set()
        return JSONResponse({"ok": slot is not None})

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_request: Request) -> JSONResponse:  # type: ignore
        # get_resolve NUNCA no event loop: scriptapp é IPC e pode pendurar —
        # thread + timeout curto mantém o server respondendo sempre
        try:
            await asyncio.wait_for(asyncio.to_thread(get_resolve), timeout=3.0)
            external = True
        except Exception:
            external = False
        runner = runner_active()
        return JSONResponse({
            "ok": True,
            "resolveConnected": external or runner,
            "mode": "external" if external else ("runner" if runner else "disconnected"),
        })
except Exception:  # custom routes are best-effort across mcp versions
    pass


if __name__ == "__main__":
    print(f"[resolve-bridge] MCP em http://127.0.0.1:{PORT}/mcp")
    mcp.run(transport="streamable-http")
