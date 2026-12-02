import json
import os
import shutil
import smtplib
import ssl
import sys
import threading
import time
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import DATA_DIR

_NOMES_CACHE_CHROMIUM = {
    "Cache",
    "Code Cache",
    "GPUCache",
    "DawnCache",
    "GrShaderCache",
    "ShaderCache",
}


class InstanciaUnicaLock:
    """Garante instância única do aplicativo usando lock de sistema operacional em arquivo."""

    def __init__(self, lock_path: Optional[Path] = None):
        self.lock_path = lock_path or (DATA_DIR / "app.lock")
        self._arquivo = None

    def adquirir(self) -> bool:
        """Tenta adquirir o lock exclusivo; retorna False se outra instância estiver ativa."""
        if self._arquivo is not None:
            return True
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            f = open(self.lock_path, "a+", encoding="utf-8")
            fd = f.fileno()
            if sys.platform == "win32":
                import msvcrt

                f.seek(0)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            f.seek(0)
            f.truncate()
            f.write(f"pid={os.getpid()} iniciado={datetime.now().isoformat()}\n")
            f.flush()
            self._arquivo = f
            return True
        except Exception:
            try:
                f.close()  # type: ignore[possibly-undefined]
            except Exception:
                pass
            self._arquivo = None
            return False

    def liberar(self) -> None:
        """Libera o lock de arquivo com segurança."""
        if self._arquivo is None:
            return
        try:
            fd = self._arquivo.fileno()
            if sys.platform == "win32":
                import msvcrt

                self._arquivo.seek(0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            self._arquivo.close()
        except Exception:
            pass
        self._arquivo = None


def escrever_json_atomico(caminho: Path, dados: Dict[str, Any]) -> None:
    """Grava JSON via arquivo temporário + fsync + os.replace para evitar corrupção em quedas de energia."""
    caminho.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = caminho.with_name(f"{caminho.name}.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=2)
        f.flush()
        try:
            os.fsync(f.fileno())
        except Exception:
            pass
    os.replace(tmp_path, caminho)


class HeartbeatMonitor:
    """Monitora batimentos do loop contínuo para detectar travamentos silenciosos."""

    def __init__(self, caminho: Optional[Path] = None, limite_segundos: int = 480):
        self.caminho = caminho or (DATA_DIR / "heartbeat.json")
        self.limite_segundos = max(60, int(limite_segundos))
        self._lock = threading.Lock()
        self._ativo = False
        self._ultimo_pulso: Optional[float] = None
        self._etapa = "parado"

    def ativar(self) -> None:
        with self._lock:
            self._ativo = True
            self._ultimo_pulso = time.time()
            self._etapa = "iniciando"
        self._persistir("iniciando", "")

    def desativar(self) -> None:
        with self._lock:
            self._ativo = False
            self._etapa = "parado"
        self._persistir("parado", "")

    def pulsar(self, etapa: str, detalhe: str = "") -> None:
        with self._lock:
            if not self._ativo:
                self._ativo = True
            self._ultimo_pulso = time.time()
            self._etapa = etapa
        self._persistir(etapa, detalhe)

    def _persistir(self, etapa: str, detalhe: str) -> None:
        try:
            escrever_json_atomico(
                self.caminho,
                {
                    "timestamp": datetime.now().isoformat(),
                    "epoch": time.time(),
                    "etapa": etapa,
                    "detalhe": detalhe,
                },
            )
        except Exception:
            pass

    def segundos_sem_pulso(self) -> Optional[float]:
        with self._lock:
            if not self._ativo or self._ultimo_pulso is None:
                return None
            return max(0.0, time.time() - self._ultimo_pulso)

    def esta_travado(self) -> bool:
        with self._lock:
            if not self._ativo or self._ultimo_pulso is None:
                return False
            return (time.time() - self._ultimo_pulso) >= self.limite_segundos


class NotificadorEmailEmergencia:
    """Envia alertas críticos por e-mail SMTP usando stdlib, com cooldown anti-spam."""

    def __init__(self, cooldown_segundos: int = 1800):
        self.cooldown_segundos = max(0, int(cooldown_segundos))
        self._lock = threading.Lock()
        self._ultimos_envios: Dict[str, float] = {}

    def enviar_email(
        self,
        assunto: str,
        corpo: str,
        host: str,
        porta: int,
        remetente: str,
        senha: str,
        destinatario: str,
        chave_cooldown: Optional[str] = None,
        forcar: bool = False,
    ) -> Tuple[bool, str]:
        host_l = (host or "").strip()
        rem_l = (remetente or "").strip()
        sen_l = (senha or "").strip()
        dest_l = (destinatario or "").strip()
        if not host_l or not rem_l or not sen_l or not dest_l:
            return False, "Configuração de e-mail incompleta."

        try:
            porta_int = int(porta)
        except (TypeError, ValueError):
            porta_int = 587

        if not forcar and chave_cooldown and self.cooldown_segundos > 0:
            with self._lock:
                ultimo = self._ultimos_envios.get(chave_cooldown)
                if ultimo is not None and (time.time() - ultimo) < self.cooldown_segundos:
                    return False, "Em período de cooldown."

        msg = EmailMessage()
        msg["Subject"] = assunto
        msg["From"] = rem_l
        msg["To"] = dest_l
        msg.set_content(corpo, charset="utf-8")

        try:
            ctx = ssl.create_default_context()
            if porta_int == 465:
                with smtplib.SMTP_SSL(host_l, porta_int, timeout=15, context=ctx) as server:
                    server.login(rem_l, sen_l)
                    server.send_message(msg)
            else:
                with smtplib.SMTP(host_l, porta_int, timeout=15) as server:
                    server.ehlo()
                    server.starttls(context=ctx)
                    server.ehlo()
                    server.login(rem_l, sen_l)
                    server.send_message(msg)

            if chave_cooldown:
                with self._lock:
                    self._ultimos_envios[chave_cooldown] = time.time()
            return True, "E-mail enviado com sucesso."
        except smtplib.SMTPAuthenticationError as auth_err:
            return (
                False,
                f"Falha de autenticação SMTP ({auth_err.smtp_code}). "
                "Se usar Gmail, utilize uma 'Senha de App' na conta Google.",
            )
        except Exception as err:
            return False, f"Erro ao enviar e-mail: {err}"


def limpar_cache_chromium_seguro(pastas_sessao: List[Path]) -> int:
    """
    Remove apenas subpastas descartáveis de cache dentro dos perfis do Chromium
    (com navegadores fechados), preservando cookies, login e IndexedDB.
    Retorna a quantidade estimada de bytes liberados.
    """
    bytes_liberados = 0
    for raiz in pastas_sessao:
        if not raiz or not raiz.exists():
            continue
        candidatos_base = [raiz, raiz / "Default"]
        for base in candidatos_base:
            if not base.exists() or not base.is_dir():
                continue
            for nome_cache in _NOMES_CACHE_CHROMIUM:
                alvo = base / nome_cache
                if not alvo.exists() or not alvo.is_dir():
                    continue
                try:
                    for item in alvo.rglob("*"):
                        try:
                            if item.is_file():
                                bytes_liberados += item.stat().st_size
                        except Exception:
                            pass
                    shutil.rmtree(alvo, ignore_errors=True)
                except Exception:
                    pass
    return bytes_liberados
