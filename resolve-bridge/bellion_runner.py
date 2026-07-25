"""Bellion Runner — ponte interna pro DaVinci Resolve FREE (SPEC-05).

A edição free bloqueia scripting externo (Studio-only), mas roda scripts do
menu Workspace → Scripts normalmente. Este script conecta DE DENTRO do Resolve
no bellion resolve-bridge (http://127.0.0.1:3316) por long-poll e executa as
ops de resolve_ops.py in-process — as tools MCP funcionam igual ao Studio.

Instalação (feita pelo Bellion; manual se precisar):
  copie este arquivo pra
  %APPDATA%\\Blackmagic Design\\DaVinci Resolve\\Support\\Fusion\\Scripts\\Utility\\Bellion Runner.py

Uso: no Resolve, com um projeto aberto → Workspace → Scripts → Bellion Runner.
Deixe rodando; pare fechando o Resolve.
"""
import importlib
import json
import os
import sys
import time
import traceback
import urllib.error
import urllib.request

BRIDGE = os.environ.get("BELLION_RESOLVE_BRIDGE", "http://127.0.0.1:3316")

# resolve_ops.py mora no checkout do Bellion — path gravado na instalação
BRIDGE_DIRS = [
    os.environ.get("BELLION_BRIDGE_DIR", ""),
    r"c:\Users\Oasis\Desktop\projetos\BELLION\PROJETOS\bellionedit\bellion\resolve-bridge",
]
for d in BRIDGE_DIRS:
    if d and os.path.isdir(d) and d not in sys.path:
        sys.path.insert(0, d)

try:
    import resolve_ops
except ImportError:
    print("[bellion-runner] resolve_ops.py não encontrado — ajuste BELLION_BRIDGE_DIR")
    raise


def _get_resolve():
    # dentro do Resolve o objeto global `resolve` existe; senão conecta in-process
    r = globals().get("resolve")
    if r is not None:
        return r
    try:
        return bmd.scriptapp("Resolve")  # type: ignore # noqa: F821 (injetado pelo Resolve)
    except NameError:
        raise RuntimeError("Rode este script DENTRO do DaVinci Resolve (Workspace → Scripts).")


def _post_result(payload):
    req = urllib.request.Request(
        f"{BRIDGE}/runner/result",
        data=json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    urllib.request.urlopen(req, timeout=10).read()


def main():
    r = _get_resolve()
    print(f"[bellion-runner] conectado ao Resolve: {r.GetProductName()} {r.GetVersionString()}")
    print(f"[bellion-runner] ponte: {BRIDGE} — deixe este script rodando")
    offline_since = None
    while True:
        try:
            resp = urllib.request.urlopen(f"{BRIDGE}/runner/poll?wait=25&gen=2", timeout=30)
            if offline_since:
                print("[bellion-runner] ponte reconectada")
                offline_since = None
            if resp.status == 204 or not (body := resp.read()):
                continue
            job = json.loads(body)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            if offline_since is None:
                offline_since = time.time()
                print("[bellion-runner] ponte offline — tentando de novo a cada 5s")
            time.sleep(5)
            continue

        op, args, job_id = job.get("op"), job.get("args") or {}, job.get("id")
        try:
            # hot-reload: pega ops novas/corrigidas sem reiniciar o runner
            importlib.reload(resolve_ops)
            fn = resolve_ops.OPS[op]
            data = fn(r, **args)
            result = {"id": job_id, "ok": True, "data": data}
            print(f"[bellion-runner] {op} ok")
        except Exception as exc:
            result = {"id": job_id, "ok": False, "error": str(exc)}
            print(f"[bellion-runner] {op} ERRO: {exc}")
            traceback.print_exc()
        try:
            _post_result(result)
        except Exception as exc:
            print(f"[bellion-runner] falha ao devolver resultado: {exc}")


main()
