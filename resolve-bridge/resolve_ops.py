"""Bellion — operações do DaVinci Resolve (SPEC-05).

Fonte única das operações da bridge. Cada op é uma função pura que recebe o
objeto `resolve` já conectado — quem conecta é o chamador:
  - server.py (external scripting, exige Resolve STUDIO), ou
  - bellion_runner.py (script interno via menu Scripts, funciona na edição FREE).

Todas retornam dicts JSON-serializáveis; erros viram RuntimeError com mensagem
clara em PT.
"""
from __future__ import annotations

import os
import re
import subprocess
from typing import List, Optional


# ── helpers ──────────────────────────────────────────────────────────────────
def _project(resolve):
    pm = resolve.GetProjectManager()
    project = pm.GetCurrentProject()
    if project is None:
        raise RuntimeError("Nenhum projeto aberto no Resolve.")
    return project


def _timeline(project, name: Optional[str] = None):
    if name:
        for i in range(1, int(project.GetTimelineCount()) + 1):
            tl = project.GetTimelineByIndex(i)
            if tl and tl.GetName() == name:
                project.SetCurrentTimeline(tl)
                return tl
        raise RuntimeError(f"Timeline não encontrada: {name}")
    tl = project.GetCurrentTimeline()
    if tl is None:
        raise RuntimeError("Nenhuma timeline ativa no projeto.")
    return tl


def _walk_pool(folder):
    """Todos os clips do Media Pool, incluindo subpastas (bins)."""
    for clip in folder.GetClipList() or []:
        yield clip
    for sub in folder.GetSubFolderList() or []:
        yield from _walk_pool(sub)


# ── ops ──────────────────────────────────────────────────────────────────────
def get_project_info(resolve):
    project = _project(resolve)
    current = project.GetCurrentTimeline()
    return {
        "project": project.GetName(),
        "fps": project.GetSetting("timelineFrameRate"),
        "timelineCount": int(project.GetTimelineCount()),
        "currentTimeline": current.GetName() if current else None,
    }


def list_timelines(resolve):
    project = _project(resolve)
    names = []
    for i in range(1, int(project.GetTimelineCount()) + 1):
        tl = project.GetTimelineByIndex(i)
        if tl:
            names.append(tl.GetName())
    return {"timelines": names}


def get_timeline_items(resolve, timeline: Optional[str] = None, track_type: str = "video"):
    project = _project(resolve)
    tl = _timeline(project, timeline)
    items = []
    for track_idx in range(1, int(tl.GetTrackCount(track_type)) + 1):
        for item in tl.GetItemListInTrack(track_type, track_idx) or []:
            items.append({
                "name": item.GetName(),
                "track": f"{track_type}{track_idx}",
                "startFrame": item.GetStart(),
                "endFrame": item.GetEnd(),
                "durationFrames": item.GetDuration(),
            })
    return {"timeline": tl.GetName(), "items": items}


def _find_bin(folder, name: str):
    if folder.GetName() == name:
        return folder
    for sub in folder.GetSubFolderList() or []:
        found = _find_bin(sub, name)
        if found:
            return found
    return None


def set_current_bin(resolve, name: str, create: bool = True):
    """Define o bin ativo do Media Pool (cria se não existir). Timelines e
    imports subsequentes caem dentro dele."""
    project = _project(resolve)
    pool = project.GetMediaPool()
    root = pool.GetRootFolder()
    target = _find_bin(root, name)
    if target is None:
        if not create:
            raise RuntimeError(f"Bin não encontrado: {name}")
        target = pool.AddSubFolder(root, name)
        if target is None:
            raise RuntimeError(f"Falha ao criar bin: {name}")
    if not pool.SetCurrentFolder(target):
        raise RuntimeError(f"SetCurrentFolder falhou pra bin: {name}")
    return {"bin": target.GetName(), "current": True}


def _frame_to_tc(frame: int, fps: float) -> str:
    fps_i = int(round(fps))
    ff = int(frame % fps_i)
    total_sec = int(frame // fps_i)
    ss = total_sec % 60
    mm = (total_sec // 60) % 60
    hh = total_sec // 3600
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def add_text_title(resolve, text: str, duration_sec: float = 3.0,
                   record_sec: Optional[float] = None, timeline: Optional[str] = None,
                   track_index: int = 1):
    """Insere um título Text+ na timeline com texto e duração customizados.
    record_sec=None -> anexa no fim da track (após o último item)."""
    project = _project(resolve)
    tl = _timeline(project, timeline)
    resolve.OpenPage("edit")
    project.SetCurrentTimeline(tl)
    fps = float(project.GetSetting("timelineFrameRate") or 24)
    dur_frames = int(round(duration_sec * fps))
    if record_sec is None:
        items = tl.GetItemListInTrack("video", track_index) or []
        target_frame = max((it.GetEnd() for it in items), default=tl.GetStartFrame())
    else:
        target_frame = int(tl.GetStartFrame() + round(record_sec * fps))
    tc = _frame_to_tc(target_frame, fps)
    if not tl.SetCurrentTimecode(tc):
        raise RuntimeError(f"SetCurrentTimecode falhou: {tc}")
    if not callable(getattr(tl, "InsertFusionTitleIntoTimeline", None)):
        raise RuntimeError("InsertFusionTitleIntoTimeline indisponível nesta versão do Resolve.")
    ok = tl.InsertFusionTitleIntoTimeline("Text+")
    if not ok:
        raise RuntimeError("InsertFusionTitleIntoTimeline('Text+') falhou.")
    # id() de proxies fusionscript não é estável entre chamadas — casa pelo
    # startFrame exato em vez de diff de identidade.
    after = tl.GetItemListInTrack("video", track_index) or []
    new_item = next((it for it in after if it.GetStart() == target_frame), None)
    if new_item is None:
        raise RuntimeError(f"Título inserido mas não localizado no startFrame {target_frame}.")
    comp = (new_item.GetFusionCompByIndex(1)
            if callable(getattr(new_item, "GetFusionCompByIndex", None)) else None)
    if comp is None:
        raise RuntimeError("Sem Fusion comp no título inserido (Text+ indisponível?).")
    tool_list = comp.GetToolList() or {}
    text_tool = None
    for t in tool_list.values():
        try:
            if t.ID == "TextPlus":
                text_tool = t
                break
        except Exception:
            continue
    if text_tool is None:
        ids = [getattr(t, "ID", "?") for t in tool_list.values()]
        raise RuntimeError(f"Tool TextPlus não encontrada no comp (tools: {ids}).")
    try:
        text_tool.SetInput("StyledText", text)
    except Exception as exc:
        raise RuntimeError(f"SetInput('StyledText', ...) levantou exceção: {exc!r}")
    try:
        applied = text_tool.GetInput("StyledText")
    except Exception as exc:
        raise RuntimeError(f"GetInput('StyledText') levantou exceção: {exc!r}")
    if applied != text:
        raise RuntimeError(f"SetInput não colou — lido de volta: {applied!r}.")
    actual_frames = new_item.GetDuration()
    note = (None if actual_frames == dur_frames else
            f"Duração real ({actual_frames}f) != pedida ({dur_frames}f) — ajuste "
            "Project Settings > Editing > Standard > Still/Titles Duration no Resolve "
            "(sem API pra isso nesta versão).")
    return {"inserted": True, "text": text, "startFrame": new_item.GetStart(),
            "endFrame": new_item.GetEnd(), "durationFrames": actual_frames,
            "requestedDurationFrames": dur_frames, "note": note}


def create_timeline(resolve, name: str):
    project = _project(resolve)
    for i in range(1, int(project.GetTimelineCount()) + 1):
        tl = project.GetTimelineByIndex(i)
        if tl and tl.GetName() == name:
            raise RuntimeError(f"Timeline já existe: {name}")
    tl = project.GetMediaPool().CreateEmptyTimeline(name)
    if tl is None:
        raise RuntimeError(f"CreateEmptyTimeline falhou pra {name!r}.")
    project.SetCurrentTimeline(tl)
    return {"created": tl.GetName(), "current": True}


def import_media(resolve, paths: List[str]):
    project = _project(resolve)
    resolve.OpenPage("media")
    pool = project.GetMediaPool()
    added = pool.ImportMedia(paths) or []
    return {"imported": len(added), "clips": [c.GetName() for c in added]}


def append_to_timeline(resolve, clip_names: List[str], timeline: Optional[str] = None):
    project = _project(resolve)
    tl = _timeline(project, timeline)
    # fora da página Edit o append pode cair só com áudio — força página+timeline
    resolve.OpenPage("edit")
    project.SetCurrentTimeline(tl)
    pool = project.GetMediaPool()
    by_name = {c.GetName(): c for c in _walk_pool(pool.GetRootFolder())}
    clips = []
    missing = []
    for name in clip_names:
        if name in by_name:
            clips.append(by_name[name])
        else:
            missing.append(name)
    if missing:
        raise RuntimeError(f"Clips não encontrados no Media Pool: {missing}")
    items = pool.AppendToTimeline(clips) or []
    return {"appended": len(items)}


def place_clip(resolve, clip_name: str, record_sec: float, track_index: int = 2,
               timeline: Optional[str] = None, duration_sec: Optional[float] = None,
               source_in_sec: float = 0.0, media_type: Optional[str] = None):
    """Posiciona um clip do Media Pool em track+timecode exatos (SFX/b-roll).

    track_index: V2=2/V3=3 pra vídeo; A2=2 pra áudio (com media_type="audio").
    media_type: None = video+audio | "video" | "audio".
    """
    project = _project(resolve)
    tl = _timeline(project, timeline)
    resolve.OpenPage("edit")
    project.SetCurrentTimeline(tl)
    pool = project.GetMediaPool()
    clip = next((c for c in _walk_pool(pool.GetRootFolder()) if c.GetName() == clip_name), None)
    if clip is None:
        raise RuntimeError(f"Clip não encontrado no Media Pool: {clip_name}")
    fps = float(project.GetSetting("timelineFrameRate") or 24)
    try:
        src_fps = float(clip.GetClipProperty("FPS") or 0) or fps
    except Exception:
        src_fps = fps
    try:
        total_frames = int(float(clip.GetClipProperty("Frames") or 0))
    except Exception:
        total_frames = 0
    start_f = int(round(source_in_sec * src_fps))
    if duration_sec is not None:
        end_f = start_f + int(round(duration_sec * src_fps))
    elif total_frames:
        end_f = total_frames
    else:
        raise RuntimeError("Não sei a duração do clip — passe duration_sec.")
    if total_frames:
        end_f = min(end_f, total_frames)
    if end_f <= start_f:
        raise RuntimeError("Range inválido (source_in_sec/duration_sec).")
    sub = {
        "mediaPoolItem": clip,
        "startFrame": start_f,
        "endFrame": end_f,
        "recordFrame": int(tl.GetStartFrame() + round(record_sec * fps)),
        "trackIndex": int(track_index),
    }
    if media_type == "video":
        sub["mediaType"] = 1
    elif media_type == "audio":
        sub["mediaType"] = 2
    items = pool.AppendToTimeline([sub]) or []
    if not items:
        raise RuntimeError("AppendToTimeline não aceitou o subclip — confere track_index/mediaType "
                           "(a track precisa existir na timeline).")
    return {"placed": clip_name, "recordSec": record_sec, "trackIndex": track_index,
            "mediaType": media_type or "both", "items": len(items)}


# propriedades de transform aceitas pelo TimelineItem.SetProperty
_TRANSFORM_PROPS = {
    "zoom": ("ZoomX", "ZoomY"),  # uniforme
    "pan": ("Pan",),
    "tilt": ("Tilt",),
    "rotation": ("RotationAngle",),
    "opacity": ("Opacity",),
}


def set_transform(resolve, clip_name: str, timeline: Optional[str] = None,
                  occurrence: int = 1, zoom: Optional[float] = None,
                  pan: Optional[float] = None, tilt: Optional[float] = None,
                  rotation: Optional[float] = None, opacity: Optional[float] = None):
    """Transform de um clip da timeline (punch-in/zoom/posição/rotação/opacidade).

    zoom: 1.0 = 100%; pan/tilt em pixels; rotation em graus; opacity 0-100.
    occurrence: qual instância do clip (1 = primeira na ordem das tracks).
    """
    project = _project(resolve)
    tl = _timeline(project, timeline)
    wanted = {"zoom": zoom, "pan": pan, "tilt": tilt, "rotation": rotation, "opacity": opacity}
    wanted = {k: v for k, v in wanted.items() if v is not None}
    if not wanted:
        raise RuntimeError("Nenhuma propriedade passada (zoom/pan/tilt/rotation/opacity).")
    seen = 0
    for track_idx in range(1, int(tl.GetTrackCount("video")) + 1):
        for item in tl.GetItemListInTrack("video", track_idx) or []:
            if item.GetName() != clip_name:
                continue
            seen += 1
            if seen != occurrence:
                continue
            if not callable(getattr(item, "SetProperty", None)):
                raise RuntimeError("SetProperty indisponível nesta versão do Resolve.")
            applied = {}
            for key, value in wanted.items():
                for prop in _TRANSFORM_PROPS[key]:
                    if item.SetProperty(prop, float(value)):
                        applied[prop] = float(value)
            if not applied:
                raise RuntimeError("SetProperty recusou os valores — confere os ranges.")
            return {"clip": clip_name, "track": f"video{track_idx}", "applied": applied}
    raise RuntimeError(f"Clip não encontrado na timeline: {clip_name}"
                       + (f" (ocorrência {occurrence})" if occurrence > 1 else ""))


def _atempo_chain(factor: float) -> str:
    """atempo só aceita 0.5-2.0 por instância — encadeia pra fatores fora disso."""
    if 0.5 <= factor <= 2.0:
        return f"atempo={factor}"
    stages = []
    f = factor
    while f > 2.0:
        stages.append(2.0)
        f /= 2.0
    while f < 0.5:
        stages.append(0.5)
        f /= 0.5
    stages.append(f)
    return ",".join(f"atempo={s}" for s in stages)


def retime_clip(resolve, clip_name: str, speed_percent: float, timeline: Optional[str] = None,
                occurrence: int = 1, out_dir: Optional[str] = None):
    """Muda a velocidade de um clip da timeline via ffmpeg (Resolve não expõe
    retime por API — nem Studio, nem free). Renderiza um novo arquivo já
    retimado (video+áudio), importa pro Media Pool e SUBSTITUI o clip na
    timeline na mesma posição/track.

    speed_percent: 100=normal, 125=25% mais rápido, 50=metade da velocidade.
    """
    project = _project(resolve)
    tl = _timeline(project, timeline)
    factor = speed_percent / 100.0
    if factor <= 0:
        raise RuntimeError("speed_percent precisa ser > 0.")
    fps = float(project.GetSetting("timelineFrameRate") or 24)
    seen = 0
    target = None
    track_index = None
    for t_idx in range(1, int(tl.GetTrackCount("video")) + 1):
        for item in tl.GetItemListInTrack("video", t_idx) or []:
            if item.GetName() != clip_name:
                continue
            seen += 1
            if seen != occurrence:
                continue
            target = item
            track_index = t_idx
            break
        if target:
            break
    if target is None:
        raise RuntimeError(f"Clip não encontrado na timeline: {clip_name}"
                           + (f" (ocorrência {occurrence})" if occurrence > 1 else ""))
    media = target.GetMediaPoolItem()
    path = media.GetClipProperty("File Path") if media else None
    if not path or not os.path.isfile(path):
        raise RuntimeError(f"Não consegui resolver o arquivo fonte do clip {clip_name!r}.")
    src_fps = float(media.GetClipProperty("FPS") or fps)
    src_in_frames = (target.GetSourceStartFrame()
                     if callable(getattr(target, "GetSourceStartFrame", None))
                     else target.GetLeftOffset())
    src_in_sec = src_in_frames / src_fps
    dur_sec = target.GetDuration() / fps
    record_sec = (target.GetStart() - tl.GetStartFrame()) / fps

    stem, ext = os.path.splitext(os.path.basename(path))
    out_dir = out_dir or os.path.dirname(path)
    out_path = os.path.join(out_dir, f"{stem}_retime_{int(round(speed_percent))}pct{ext}")
    # -ss/-t ANTES do -i (seek de input) — depois do -i eles interagem mal com
    # o setpts (que rescala o tempo), e o trim acaba caindo fora do stream
    # filtrado ("No filtered frames for output stream", saída vazia/261 bytes).
    # -r EXPLÍCITO é obrigatório: sem isso o libx264 recalcula uma frame rate
    # própria a partir do setpts (ex.: 30fps virou ~25fps num teste real),
    # dessincronizando o cálculo de endFrame (que assume src_fps) da timeline.
    cmd = ["ffmpeg", "-y", "-ss", str(src_in_sec), "-t", str(dur_sec), "-i", path,
           "-vf", f"setpts=PTS/{factor}", "-af", _atempo_chain(factor),
           "-r", str(src_fps),
           "-c:v", "libx264", "-preset", "fast", "-crf", "18",
           "-c:a", "aac", "-movflags", "+faststart", out_path]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except FileNotFoundError:
        raise RuntimeError("ffmpeg não encontrado no PATH — instale ou aponte o PATH.")
    if proc.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) < 1024:
        tail = "\n".join(proc.stderr.splitlines()[-8:])
        raise RuntimeError(f"ffmpeg falhou (exit {proc.returncode}): {tail}")

    pool = project.GetMediaPool()
    imported = pool.ImportMedia([out_path]) or []
    if not imported:
        raise RuntimeError(f"Import falhou pro arquivo retimado: {out_path}")
    new_clip = imported[0]
    new_dur_sec = dur_sec / factor

    if not tl.DeleteClips([target], True):
        raise RuntimeError("Falha ao remover o clip original antes de substituir.")
    sub = {
        "mediaPoolItem": new_clip,
        "startFrame": 0,
        "endFrame": int(round(new_dur_sec * src_fps)),
        "recordFrame": int(tl.GetStartFrame() + round(record_sec * fps)),
        "trackIndex": int(track_index),
    }
    items = pool.AppendToTimeline([sub]) or []
    if not items:
        raise RuntimeError("Clip retimado gerado e importado, mas AppendToTimeline falhou "
                           f"ao recolocar na timeline (arquivo: {out_path}).")
    return {"originalClip": clip_name, "speedPercent": speed_percent,
            "outFile": out_path, "recordSec": record_sec,
            "originalDurationSec": round(dur_sec, 3), "newDurationSec": round(new_dur_sec, 3),
            "trackIndex": track_index}


def duplicate_timeline(resolve, source: Optional[str] = None, new_name: Optional[str] = None):
    """Duplica uma timeline (edição template-safe: edita a cópia, preserva o modelo)."""
    project = _project(resolve)
    tl = _timeline(project, source)
    if not callable(getattr(tl, "DuplicateTimeline", None)):
        raise RuntimeError("DuplicateTimeline indisponível nesta versão do Resolve.")
    dup = tl.DuplicateTimeline(new_name) if new_name else tl.DuplicateTimeline()
    if dup is None:
        raise RuntimeError("DuplicateTimeline falhou (nome já existe?).")
    project.SetCurrentTimeline(dup)
    return {"source": tl.GetName(), "duplicated": dup.GetName(), "current": True}


def add_marker(resolve, frame: int, color: str = "Blue", note: str = "",
               timeline: Optional[str] = None):
    project = _project(resolve)
    tl = _timeline(project, timeline)
    ok = tl.AddMarker(int(frame), color, note or "Bellion", note, 1)
    if not ok:
        raise RuntimeError("AddMarker retornou falha (frame já tem marcador?)")
    return {"ok": True, "frame": frame, "color": color}


def set_lut(resolve, clip_name: str, lut_path: str, timeline: Optional[str] = None):
    project = _project(resolve)
    tl = _timeline(project, timeline)
    for track_idx in range(1, int(tl.GetTrackCount("video")) + 1):
        for item in tl.GetItemListInTrack("video", track_idx) or []:
            if item.GetName() == clip_name:
                if item.SetLUT(1, lut_path):
                    return {"ok": True, "clip": clip_name, "lut": lut_path}
                raise RuntimeError("SetLUT falhou — confere o path do .cube e a versão do Resolve.")
    raise RuntimeError(f"Clip não encontrado na timeline: {clip_name}")


def import_fcpxml(resolve, path: str, timeline_name: Optional[str] = None):
    project = _project(resolve)
    pool = project.GetMediaPool()
    kwargs = {"timelineName": timeline_name} if timeline_name else None
    tl = pool.ImportTimelineFromFile(path, kwargs) if kwargs else pool.ImportTimelineFromFile(path)
    if tl is None:
        raise RuntimeError(f"ImportTimelineFromFile falhou pra {path} — arquivo válido?")
    return {"imported": tl.GetName()}


def delete_range(resolve, tc_in: float, tc_out: float, timeline: Optional[str] = None,
                 track_type: str = "all", ripple: bool = True):
    project = _project(resolve)
    tl = _timeline(project, timeline)
    fps = float(project.GetSetting("timelineFrameRate") or 24)
    start_tl = tl.GetStartFrame()
    f_in = int(start_tl + round(tc_in * fps))
    f_out = int(start_tl + round(tc_out * fps))
    track_types = ["video", "audio"] if track_type == "all" else [track_type]
    # fusionscript: método ausente vira atributo None (hasattr=True!) — checa callable
    can_split = callable(getattr(tl, "SplitClip", None))
    victims = []
    for tt in track_types:
        for track_idx in range(1, int(tl.GetTrackCount(tt)) + 1):
            if can_split:
                for item in list(tl.GetItemListInTrack(tt, track_idx) or []):
                    if item.GetStart() < f_in < item.GetEnd():
                        tl.SplitClip(item, f_in)
                # refetch pós-split antes de cortar a borda direita
                for item in list(tl.GetItemListInTrack(tt, track_idx) or []):
                    if item.GetStart() < f_out < item.GetEnd():
                        tl.SplitClip(item, f_out)
            victims.extend(it for it in (tl.GetItemListInTrack(tt, track_idx) or [])
                           if it.GetStart() >= f_in and it.GetEnd() <= f_out)
    deleted = 0
    # um único DeleteClips: com ripple, video+audio deslocam juntos e em sincronia
    if victims and tl.DeleteClips(victims, ripple):
        deleted = len(victims)
    return {"deletedItems": deleted, "frames": [f_in, f_out], "fps": fps,
            "ripple": ripple,
            "note": None if can_split else
            "SplitClip indisponível (Resolve < 19) — só clips 100% dentro do range foram removidos."}


def cut_silences(resolve, threshold_db: float = -26.0, min_silence_sec: float = 0.4,
                 timeline: Optional[str] = None):
    project = _project(resolve)
    tl = _timeline(project, timeline)
    items = tl.GetItemListInTrack("video", 1) or []
    if not items:
        raise RuntimeError("Timeline sem clips na V1.")
    item = items[0]
    media = item.GetMediaPoolItem()
    path = media.GetClipProperty("File Path") if media else None
    if not path:
        raise RuntimeError("Não consegui resolver o arquivo do 1º clip.")
    try:
        proc = subprocess.run(
            ["ffmpeg", "-i", path, "-af",
             f"silencedetect=noise={threshold_db}dB:d={min_silence_sec}", "-f", "null", "-"],
            capture_output=True, text=True, timeout=1800)
    except FileNotFoundError:
        raise RuntimeError("ffmpeg não encontrado no PATH — instale ou aponte o PATH.")
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.splitlines()[-5:])
        raise RuntimeError(f"ffmpeg falhou (exit {proc.returncode}): {tail}")
    silences = []
    start = None
    for line in proc.stderr.splitlines():
        m = re.search(r"silence_start: ([\d.]+)", line)
        if m:
            start = float(m.group(1))
        m = re.search(r"silence_end: ([\d.]+)", line)
        if m and start is not None:
            silences.append((start, float(m.group(1))))
            start = None
    fps = float(project.GetSetting("timelineFrameRate") or 24)
    src_fps = float(media.GetClipProperty("FPS") or fps)
    src_in_frames = (item.GetSourceStartFrame()
                     if callable(getattr(item, "GetSourceStartFrame", None))
                     else item.GetLeftOffset())
    src_in_sec = src_in_frames / src_fps
    dur_sec = item.GetDuration() / fps
    src_out_sec = src_in_sec + dur_sec

    if callable(getattr(tl, "SplitClip", None)):
        # Studio/19+: razor in-place. silencedetect mede segundos do ARQUIVO;
        # delete_range opera em segundos da TIMELINE → converte.
        clip_start_sec = (item.GetStart() - tl.GetStartFrame()) / fps
        ranges = []
        for s, e in silences:
            a = clip_start_sec + (s - src_in_sec)
            b = clip_start_sec + (e - src_in_sec)
            a, b = max(a, clip_start_sec), min(b, clip_start_sec + dur_sec)
            if b - a > 0.05:
                ranges.append((a, b))
        removed = 0
        # remove de trás pra frente pra não deslocar os offsets seguintes
        for a, b in reversed(ranges):
            delete_range(resolve, a, b, timeline)
            removed += 1
        return {"silences": len(silences), "mode": "razor", "removedRanges": removed,
                "detail": [[round(a, 2), round(b, 2)] for a, b in ranges]}

    # Edição FREE (sem SplitClip): rebuild NÃO-DESTRUTIVO — nova timeline só
    # com os trechos falados, via subclips {mediaPoolItem, startFrame, endFrame}.
    keep = []
    cursor = src_in_sec
    for s, e in silences:
        s, e = max(s, src_in_sec), min(e, src_out_sec)
        if e <= cursor:
            continue
        if s - cursor > 0.1:
            keep.append((cursor, s))
        cursor = max(cursor, e)
    if src_out_sec - cursor > 0.1:
        keep.append((cursor, src_out_sec))
    if not keep:
        raise RuntimeError("Nenhum trecho falado sobrou — confere threshold/min_silence.")
    pool = project.GetMediaPool()
    base = f"{tl.GetName()} — sem silêncios"
    existing = set()
    for i in range(1, int(project.GetTimelineCount()) + 1):
        t = project.GetTimelineByIndex(i)
        if t:
            existing.add(t.GetName())
    new_name = base
    n = 2
    while new_name in existing:
        new_name = f"{base} {n}"
        n += 1
    new_tl = pool.CreateEmptyTimeline(new_name)
    if new_tl is None:
        raise RuntimeError(f"CreateEmptyTimeline falhou pra {new_name!r}.")
    project.SetCurrentTimeline(new_tl)
    subclips = [{"mediaPoolItem": media,
                 "startFrame": int(round(a * src_fps)),
                 "endFrame": int(round(b * src_fps))} for a, b in keep]
    added = pool.AppendToTimeline(subclips) or []
    return {"silences": len(silences), "mode": "rebuild", "timeline": new_name,
            "segments": len(keep), "appended": len(added),
            "detail": [[round(a, 2), round(b, 2)] for a, b in keep]}


def render(resolve, preset: Optional[str] = None, out_dir: Optional[str] = None,
           timeline: Optional[str] = None):
    project = _project(resolve)
    _timeline(project, timeline)
    if preset:
        if not project.LoadRenderPreset(preset):
            raise RuntimeError(f"Preset não encontrado: {preset}")
    target = out_dir or os.path.join(os.path.expanduser("~"), "Videos")
    project.SetRenderSettings({"TargetDir": target})
    job = project.AddRenderJob()
    if not job:
        raise RuntimeError("AddRenderJob falhou.")
    project.StartRendering([job])
    return {"job": job, "targetDir": target, "note": "acompanhe o progresso no Resolve"}


OPS = {
    "get_project_info": get_project_info,
    "list_timelines": list_timelines,
    "set_current_bin": set_current_bin,
    "add_text_title": add_text_title,
    "create_timeline": create_timeline,
    "get_timeline_items": get_timeline_items,
    "import_media": import_media,
    "append_to_timeline": append_to_timeline,
    "place_clip": place_clip,
    "set_transform": set_transform,
    "retime_clip": retime_clip,
    "duplicate_timeline": duplicate_timeline,
    "add_marker": add_marker,
    "set_lut": set_lut,
    "import_fcpxml": import_fcpxml,
    "delete_range": delete_range,
    "cut_silences": cut_silences,
    "render": render,
}
