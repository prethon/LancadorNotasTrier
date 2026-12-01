import os
import re
import sys
import threading
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional

from .config import LOGS_DIR, ERROS_PRINTS_DIR

_DIAG_LOCK = threading.Lock()
_HOOKS_INSTALADOS = False


def classificar_severidade_linha(linha: str) -> str:
    """
    Classifica uma linha de log em 'erro', 'aviso', 'sucesso' ou 'normal'
    para destacar no terminal da interface e filtrar gravação no log de erros.
    """
    txt = (linha or "").strip()
    if not txt:
        return "normal"

    low = txt.lower()

    marcadores_erro = (
        "❌",
        "- erro]",
        "- erro ",
        "erro definitivo",
        "exceção",
        "excecao",
        "traceback (",
        "watchdog",
        "timeout",
        "bloqueado anti-falso-positivo",
        "desconectado — qr code",
        "desconectado - qr code",
        "falha crítica",
        "falha critica",
        "erro ao ",
        "erro na ",
        "erro no ",
    )
    if any(m in low for m in marcadores_erro):
        return "erro"

    marcadores_aviso = (
        "⚠️",
        "- aviso]",
        "aviso ao ",
        "aviso no ",
        "aviso na ",
        "falha ao ",
        "falha temporária",
        "falha temporaria",
        "nova tentativa",
        "não foi possível",
        "nao foi possivel",
        "abortado",
        "sem conexão",
        "sem conexao",
        "qr code necessário",
        "qr code necessario",
    )
    if any(m in low for m in marcadores_aviso):
        return "aviso"

    marcadores_sucesso = (
        "✅",
        "👍",
        "🚀",
        "lançada com sucesso",
        "lancada com sucesso",
        "lançamento concluído",
        "lancamento concluido",
        "pronta!",
    )
    if any(m in low for m in marcadores_sucesso):
        return "sucesso"

    return "normal"


def eh_linha_erro_ou_aviso(linha: str) -> bool:
    """Retorna True se a linha representar erro, aviso ou falha relevante."""
    return classificar_severidade_linha(linha) in ("erro", "aviso")


def limpar_logs_antigos(log_dir: Path, padrao: str, dias_retencao: int) -> None:
    """Remove arquivos de log mais antigos que dias_retencao sem propagar exceções."""
    try:
        limite = datetime.now() - timedelta(days=dias_retencao)
        for arq in log_dir.glob(padrao):
            try:
                if datetime.fromtimestamp(arq.stat().st_mtime) < limite:
                    arq.unlink()
            except Exception:
                pass
    except Exception:
        pass


def gravar_linhas_disco(caminho: Path, linhas: List[str], fsync: bool = False) -> None:
    """Grava linhas no arquivo informado com flush imediato e proteção contra disco bloqueado."""
    try:
        caminho.parent.mkdir(parents=True, exist_ok=True)
        with open(caminho, mode="a", encoding="utf-8") as f:
            for linha in linhas:
                f.write(linha)
            f.flush()
            if fsync:
                try:
                    os.fsync(f.fileno())
                except Exception:
                    pass
    except Exception:
        pass


def registrar_excecao_log(
    contexto: str,
    exc: Optional[BaseException] = None,
    log_dir: Optional[Path] = None,
) -> None:
    """
    Grava o traceback completo de uma exceção diretamente em data/logs/erros_YYYY-MM-DD.log
    com flush/fsync imediato, sem poluir o terminal visual da interface.
    """
    try:
        alvo_dir = log_dir or LOGS_DIR
        agora = datetime.now()
        hoje_str = agora.strftime("%Y-%m-%d")
        hora_str = agora.strftime("%H:%M:%S")

        if exc is not None:
            tb_texto = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()
        else:
            tb_texto = traceback.format_exc().strip()

        if not tb_texto or tb_texto == "NoneType: None":
            tb_texto = repr(exc) if exc is not None else "(sem traceback disponível)"

        linhas = [
            f"[{hora_str}] === EXCEÇÃO ({contexto}) ===\n",
            *[f"[{hora_str}] {l}\n" for l in tb_texto.splitlines()],
            f"[{hora_str}] === FIM EXCEÇÃO ===\n",
        ]
        with _DIAG_LOCK:
            gravar_linhas_disco(alvo_dir / f"erros_{hoje_str}.log", linhas, fsync=True)
    except Exception:
        pass


def instalar_hooks_globais(log_dir: Optional[Path] = None) -> None:
    """Instala captura global de exceções não tratadas no processo principal e em threads."""
    global _HOOKS_INSTALADOS
    if _HOOKS_INSTALADOS:
        return
    _HOOKS_INSTALADOS = True

    alvo_dir = log_dir or LOGS_DIR
    hook_sys_anterior = sys.excepthook

    def _hook_sys(exc_type, exc_value, exc_tb):
        if not issubclass(exc_type, KeyboardInterrupt):
            registrar_excecao_log("Erro Não Tratado (Main)", exc_value, log_dir=alvo_dir)
        try:
            hook_sys_anterior(exc_type, exc_value, exc_tb)
        except Exception:
            pass

    sys.excepthook = _hook_sys

    if hasattr(threading, "excepthook"):
        hook_thr_anterior = threading.excepthook

        def _hook_thread(args):
            nome_thread = getattr(getattr(args, "thread", None), "name", "Thread")
            if getattr(args, "exc_type", None) and not issubclass(args.exc_type, SystemExit):
                registrar_excecao_log(
                    f"Erro Não Tratado ({nome_thread})",
                    getattr(args, "exc_value", None),
                    log_dir=alvo_dir,
                )
            try:
                hook_thr_anterior(args)
            except Exception:
                pass

        threading.excepthook = _hook_thread


def salvar_screenshot_diagnostico(
    page,
    identificador: str = "erro",
    diretorio: Optional[Path] = None,
    max_prints: int = 50,
    rotulo_log: str = "Diagnóstico",
) -> Optional[Path]:
    """
    Captura screenshot do navegador em falhas críticas e mantém rotação automática
    dos últimos max_prints arquivos em reports/erros_prints/.
    """
    try:
        if not page or page.is_closed():
            return None
        pasta = diretorio or ERROS_PRINTS_DIR
        pasta.mkdir(parents=True, exist_ok=True)
        ident_limpo = re.sub(r"[^\w-]", "_", str(identificador or "erro")).strip("_") or "erro"
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        caminho = pasta / f"{ident_limpo}_{ts}.png"
        page.screenshot(path=str(caminho), full_page=False)
        print(f"[{rotulo_log} - Evidência] Print do erro salvo em: reports/erros_prints/{caminho.name}")

        prints = sorted(
            pasta.glob("*.png"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for antigo in prints[max_prints:]:
            try:
                antigo.unlink()
            except Exception:
                pass
        return caminho
    except Exception as err_print:
        print(f"[{rotulo_log} - Aviso] Não foi possível salvar print do erro: {err_print}")
        return None
