import os
import sqlite3
import hashlib
import threading
import zipfile
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple, Iterator
from .config import DB_PATH, BASE_DIR

_DB_INIT_LOCK = threading.Lock()
_DB_INICIALIZADO_PATH: Optional[str] = None
BANCO_FOI_RESTAURADO: bool = False


@contextmanager
def get_connection() -> Iterator[sqlite3.Connection]:
    """Retorna uma conexão SQLite com commit/rollback automático e fechamento garantido."""
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _arquivo_sqlite_integro(caminho: Path) -> bool:
    """Valida a integridade estrutural de um arquivo SQLite via PRAGMA quick_check."""
    conn_chk = None
    try:
        conn_chk = sqlite3.connect(caminho, timeout=5.0)
        row = conn_chk.execute("PRAGMA quick_check").fetchone()
        return bool(row and str(row[0]).strip().lower() == "ok")
    except Exception:
        return False
    finally:
        if conn_chk is not None:
            try:
                conn_chk.close()
            except Exception:
                pass


def _verificar_e_restaurar_banco_corrompido(backups_dir: Optional[Path] = None) -> bool:
    """
    Verifica a integridade de DB_PATH antes de usar; se corrompido, preserva o arquivo
    danificado e restaura automaticamente o backup .zip mais recente válido.
    """
    global BANCO_FOI_RESTAURADO
    db_file = Path(DB_PATH)
    if not db_file.exists() or db_file.stat().st_size == 0:
        return False
    if _arquivo_sqlite_integro(db_file):
        return False

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    corrompido_dest = db_file.with_name(f"{db_file.stem}.corrompido_{ts}{db_file.suffix}")
    try:
        os.replace(db_file, corrompido_dest)
    except Exception:
        pass
    for sufixo in ("-wal", "-shm"):
        aux = Path(f"{db_file}{sufixo}")
        if aux.exists():
            try:
                aux.unlink()
            except Exception:
                pass

    pasta_bkp = backups_dir or (BASE_DIR / "backups")
    if pasta_bkp.exists():
        zips = sorted(pasta_bkp.glob("backup_*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
        for zpath in zips:
            tmp_restore = db_file.with_name(f"{db_file.name}.restoring")
            try:
                with zipfile.ZipFile(zpath, "r") as zf:
                    if "notas.db" not in zf.namelist():
                        continue
                    with zf.open("notas.db") as src_f, open(tmp_restore, "wb") as dst_f:
                        dst_f.write(src_f.read())
                if _arquivo_sqlite_integro(tmp_restore):
                    os.replace(tmp_restore, db_file)
                    BANCO_FOI_RESTAURADO = True
                    print(
                        f"[DB - Auto-Restauração] ⚠️ Banco corrompido detectado! "
                        f"Restaurado automaticamente a partir de {zpath.name}."
                    )
                    return True
            except Exception:
                pass
            finally:
                if tmp_restore.exists():
                    try:
                        tmp_restore.unlink()
                    except Exception:
                        pass

    print(
        f"[DB - Alerta] ⚠️ Banco corrompido movido para {corrompido_dest.name}; "
        "nenhum backup válido encontrado, recriando banco limpo."
    )
    return False


def init_db() -> None:
    """Verifica integridade, cria tabelas/índices e ativa modo WAL (uma vez por caminho de banco)."""
    global _DB_INICIALIZADO_PATH
    caminho_atual = str(Path(DB_PATH).resolve())
    if _DB_INICIALIZADO_PATH == caminho_atual and Path(DB_PATH).exists():
        return

    with _DB_INIT_LOCK:
        if _DB_INICIALIZADO_PATH == caminho_atual and Path(DB_PATH).exists():
            return
        _verificar_e_restaurar_banco_corrompido()
        with get_connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
            except Exception:
                pass
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS notas (
                    id_unico TEXT PRIMARY KEY,
                    origem_contato TEXT NOT NULL,
                    chat_origem TEXT,
                    numero_nota TEXT NOT NULL,
                    status TEXT NOT NULL,
                    tentativas INTEGER DEFAULT 0,
                    mensagem_erro TEXT,
                    criado_em TEXT NOT NULL,
                    atualizado_em TEXT NOT NULL
                )
                """
            )
            try:
                cursor.execute("ALTER TABLE notas ADD COLUMN chat_origem TEXT")
            except sqlite3.OperationalError:
                pass
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_notas_status ON notas(status)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_notas_numero ON notas(numero_nota)"
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS whatsapp_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tipo TEXT NOT NULL,
                    destino TEXT NOT NULL,
                    numero_nota TEXT,
                    mensagem TEXT,
                    mensagem_fallback TEXT,
                    tentativas INTEGER DEFAULT 0,
                    criado_em TEXT NOT NULL,
                    atualizado_em TEXT NOT NULL
                )
                """
            )
            conn.commit()
        _DB_INICIALIZADO_PATH = caminho_atual


def compactar_wal() -> None:
    """Força checkpoint do WAL do SQLite para evitar crescimento do arquivo .db-wal em longa execução."""
    try:
        if not Path(DB_PATH).exists():
            return
        with get_connection() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception:
        pass


def gerar_id_unico(origem_contato: str, numero_nota: str) -> str:
    """Gera um hash SHA-256 único para garantir anti-duplicação."""
    chave = f"{origem_contato.strip().lower()}_{numero_nota.strip()}"
    return hashlib.sha256(chave.encode("utf-8")).hexdigest()


def inserir_nota(numero_nota: str, origem_contato: str = "WhatsApp", chat_origem: Optional[str] = None) -> bool:
    """
    Insere uma nota com status 'pendente' se ainda não existir.
    Retorna True se for inserida com sucesso ou False se já existir (duplicada local).
    """
    init_db()
    id_unico = gerar_id_unico(origem_contato, numero_nota)
    chat_limpo = (chat_origem or origem_contato).strip()
    agora = datetime.now().isoformat()

    with get_connection() as conn:
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO notas (
                    id_unico, origem_contato, chat_origem, numero_nota, status, tentativas, criado_em, atualizado_em
                ) VALUES (?, ?, ?, ?, 'pendente', 0, ?, ?)
                """,
                (id_unico, origem_contato.strip(), chat_limpo, numero_nota.strip(), agora, agora),
            )
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            # Já existe no banco local (anti-duplicação)
            return False


def obter_status_nota(origem_contato: str, numero_nota: str) -> Optional[str]:
    """Retorna o status atual da nota no banco local, ou None se não existir."""
    init_db()
    id_unico = gerar_id_unico(origem_contato, numero_nota)
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT status FROM notas WHERE id_unico = ?", (id_unico,))
        row = cursor.fetchone()
        return row["status"] if row else None


def obter_nota_por_id(id_unico: str) -> Optional[Dict[str, Any]]:
    """Retorna o registro completo da nota pelo id_unico, ou None."""
    init_db()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM notas WHERE id_unico = ?", (id_unico,))
        row = cursor.fetchone()
        return dict(row) if row else None


def obter_notas_por_status(status: str) -> List[Dict[str, Any]]:
    """Retorna todas as notas que estão em um status específico, ordenadas da mais antiga para a mais nova."""
    init_db()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM notas WHERE status = ? ORDER BY criado_em ASC",
            (status.strip(),),
        )
        return [dict(row) for row in cursor.fetchall()]


def agendar_verificacao_duplicidade(
    origem_contato: str,
    numero_nota: str,
    chat_origem: Optional[str] = None,
) -> Optional[str]:
    """
    Quando uma nota marcada como 'lancado' ou 'duplicada_erp' é reenviada no WhatsApp,
    agenda status 'verificar_duplicidade' para conferência real no ERP (sem perder o status original).
    Retorna o status anterior caso agendado, ou None se não aplicável.
    """
    init_db()
    id_unico = gerar_id_unico(origem_contato, numero_nota)
    agora = datetime.now().isoformat()
    chat_limpo = chat_origem.strip() if chat_origem and chat_origem.strip() else None
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT status FROM notas WHERE id_unico = ?", (id_unico,))
        row = cursor.fetchone()
        if not row:
            return None
        status_ant = row["status"]
        if status_ant not in ("lancado", "duplicada_erp"):
            return None
        cursor.execute(
            """
            UPDATE notas
            SET status = 'verificar_duplicidade',
                tentativas = 0,
                chat_origem = COALESCE(?, chat_origem),
                mensagem_erro = ?,
                atualizado_em = ?
            WHERE id_unico = ?
            """,
            (chat_limpo, f"recheck_duplicidade:{status_ant}", agora, id_unico),
        )
        conn.commit()
        return status_ant


def reabrir_nota_por_numero(numero_nota: str) -> int:
    """
    Recoloca todas as ocorrências de uma NF específica na fila como 'pendente' (zerando tentativas).
    Se não existir no banco local, insere uma nova entrada com origem 'Painel_Manual'.
    Retorna a quantidade de registros colocados na fila.
    """
    init_db()
    num_limpo = numero_nota.strip()
    if not num_limpo:
        return 0
    agora = datetime.now().isoformat()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE notas
            SET status = 'pendente',
                tentativas = 0,
                mensagem_erro = NULL,
                atualizado_em = ?
            WHERE numero_nota = ?
            """,
            (agora, num_limpo),
        )
        atualizados = cursor.rowcount
        conn.commit()
    if atualizados == 0:
        inserir_nota(numero_nota=num_limpo, origem_contato="Painel_Manual")
        return 1
    return atualizados


def excluir_nota_por_numero(numero_nota: str, status_alvo: Optional[str] = None) -> int:
    """
    Remove do banco local registros de uma NF específica (opcionalmente filtrando por status).
    Retorna a quantidade de registros removidos.
    """
    init_db()
    num_limpo = (numero_nota or "").strip()
    if not num_limpo:
        return 0
    with get_connection() as conn:
        cursor = conn.cursor()
        if status_alvo:
            cursor.execute(
                "DELETE FROM notas WHERE numero_nota = ? AND status = ?",
                (num_limpo, status_alvo.strip()),
            )
        else:
            cursor.execute(
                "DELETE FROM notas WHERE numero_nota = ?",
                (num_limpo,),
            )
        removidos = cursor.rowcount
        conn.commit()
        return removidos


def excluir_nota_por_id(id_unico: str) -> int:
    """Remove do banco local o registro correspondente ao id_unico informado."""
    init_db()
    chave = (id_unico or "").strip()
    if not chave:
        return 0
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM notas WHERE id_unico = ?", (chave,))
        removidos = cursor.rowcount
        conn.commit()
        return removidos


def obter_notas_pendentes(
    limite: Optional[int] = None,
    incluir_em_cooldown: bool = False,
    cooldown_segundos: int = 30,
) -> List[Dict[str, Any]]:
    """
    Obtém as notas pendentes, em verificação de reenvio ou aguardando retry após cooldown.
    Por padrão filtra notas em 'aguardando_retry' cujo cooldown ainda não expirou.
    """
    init_db()
    with get_connection() as conn:
        cursor = conn.cursor()
        if incluir_em_cooldown:
            query = """
                SELECT * FROM notas
                WHERE status IN ('pendente', 'verificar_duplicidade', 'aguardando_retry')
                ORDER BY CASE
                    WHEN status = 'pendente' THEN 0
                    WHEN status = 'verificar_duplicidade' THEN 1
                    ELSE 2
                END, criado_em ASC
            """
            params: List[Any] = []
        else:
            cutoff_iso = (datetime.now() - timedelta(seconds=cooldown_segundos)).isoformat()
            query = """
                SELECT * FROM notas
                WHERE status IN ('pendente', 'verificar_duplicidade')
                   OR (status = 'aguardando_retry' AND atualizado_em <= ?)
                ORDER BY CASE
                    WHEN status = 'pendente' THEN 0
                    WHEN status = 'verificar_duplicidade' THEN 1
                    ELSE 2
                END, criado_em ASC
            """
            params = [cutoff_iso]

        if limite and limite > 0:
            query += f" LIMIT {int(limite)}"
        cursor.execute(query, params)
        rows = cursor.fetchall()
        return [dict(row) for row in rows]


def atualizar_status_nota(
    id_unico: str,
    novo_status: str,
    mensagem_erro: Optional[str] = None
) -> None:
    """
    Atualiza o status da nota e incrementa tentativas em caso de erro.
    Status válidos: 'pendente', 'verificar_duplicidade', 'aguardando_retry', 'lancado', 'duplicada_erp', 'produto_sem_cadastro', 'medicamento_controlado', 'nota_inexistente', 'erro'
    """
    init_db()
    agora = datetime.now().isoformat()
    incrementar_tentativa = 1 if novo_status in ("erro", "aguardando_retry", "duplicada_erp", "produto_sem_cadastro", "medicamento_controlado", "nota_inexistente") else 0

    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE notas
            SET status = ?,
                tentativas = tentativas + ?,
                mensagem_erro = ?,
                atualizado_em = ?
            WHERE id_unico = ?
            """,
            (novo_status, incrementar_tentativa, mensagem_erro, agora, id_unico),
        )
        conn.commit()


def registrar_falha_lancamento(
    id_unico: str,
    mensagem_erro: Optional[str] = None,
    max_tentativas: int = 3,
) -> Tuple[str, int]:
    """
    Registra uma falha técnica no lançamento da NF.
    Enquanto não atingir max_tentativas, marca como 'aguardando_retry' para tentar novamente
    automaticamente após cooldown; ao atingir max_tentativas, marca definitivamente como 'erro'.
    Retorna (novo_status, total_tentativas).
    """
    init_db()
    agora = datetime.now().isoformat()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT tentativas FROM notas WHERE id_unico = ?", (id_unico,))
        row = cursor.fetchone()
        tentativas_atuais = int(row["tentativas"] or 0) if row else 0
        nova_tentativa = tentativas_atuais + 1
        novo_status = "aguardando_retry" if nova_tentativa < max_tentativas else "erro"

        cursor.execute(
            """
            UPDATE notas
            SET status = ?,
                tentativas = ?,
                mensagem_erro = ?,
                atualizado_em = ?
            WHERE id_unico = ?
            """,
            (novo_status, nova_tentativa, mensagem_erro, agora, id_unico),
        )
        conn.commit()
        return novo_status, nova_tentativa


def reprocessar_erros() -> int:
    """
    Move todas as notas com status 'erro' de volta para 'pendente' (zerando tentativas)
    para que sejam reprocessadas no próximo ciclo. Retorna a quantidade reativada.
    """
    init_db()
    agora = datetime.now().isoformat()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE notas
            SET status = 'pendente',
                tentativas = 0,
                mensagem_erro = NULL,
                atualizado_em = ?
            WHERE status = 'erro'
            """,
            (agora,),
        )
        conn.commit()
        return cursor.rowcount


def obter_resumo_estatisticas() -> Dict[str, int]:
    """Retorna o total de notas por status."""
    init_db()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT status, COUNT(*) as total FROM notas GROUP BY status")
        rows = cursor.fetchall()
        return {row["status"]: row["total"] for row in rows}


def enfileirar_pendencia_whatsapp(
    tipo: str,
    destino: str,
    numero_nota: str = "",
    mensagem: str = "",
    mensagem_fallback: str = "",
) -> int:
    """Salva uma reação, resposta ou alerta do WhatsApp que falhou para reenvio automático."""
    init_db()
    agora = datetime.now().isoformat()
    tipo_l = (tipo or "").strip()
    dest_l = (destino or "").strip()
    num_l = (numero_nota or "").strip()
    msg_l = (mensagem or "").strip()
    fb_l = (mensagem_fallback or "").strip()
    if not tipo_l or not dest_l:
        return 0

    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id FROM whatsapp_outbox
            WHERE tipo = ? AND destino = ? AND COALESCE(numero_nota, '') = ? AND COALESCE(mensagem, '') = ?
            LIMIT 1
            """,
            (tipo_l, dest_l, num_l, msg_l),
        )
        existente = cursor.fetchone()
        if existente:
            return int(existente["id"])

        cursor.execute(
            """
            INSERT INTO whatsapp_outbox (
                tipo, destino, numero_nota, mensagem, mensagem_fallback, tentativas, criado_em, atualizado_em
            ) VALUES (?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (tipo_l, dest_l, num_l, msg_l, fb_l, agora, agora),
        )
        conn.commit()
        return int(cursor.lastrowid or 0)


def obter_pendencias_whatsapp(
    limite: int = 5,
    max_tentativas: int = 5,
    max_idade_horas: int = 24,
) -> List[Dict[str, Any]]:
    """Limpa itens expirados e retorna as pendências elegíveis de reenvio no WhatsApp."""
    init_db()
    cutoff_iso = (datetime.now() - timedelta(hours=max_idade_horas)).isoformat()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM whatsapp_outbox WHERE tentativas >= ? OR criado_em < ?",
            (int(max_tentativas), cutoff_iso),
        )
        cursor.execute(
            "SELECT * FROM whatsapp_outbox ORDER BY id ASC LIMIT ?",
            (max(1, int(limite)),),
        )
        rows = cursor.fetchall()
        conn.commit()
        return [dict(row) for row in rows]


def remover_pendencia_whatsapp(item_id: int) -> None:
    """Remove da fila de saída do WhatsApp após envio bem-sucedido."""
    init_db()
    with get_connection() as conn:
        conn.execute("DELETE FROM whatsapp_outbox WHERE id = ?", (int(item_id),))
        conn.commit()


def registrar_tentativa_pendencia_whatsapp(item_id: int) -> None:
    """Incrementa o contador de tentativas de uma pendência da fila do WhatsApp."""
    init_db()
    agora = datetime.now().isoformat()
    with get_connection() as conn:
        conn.execute(
            "UPDATE whatsapp_outbox SET tentativas = tentativas + 1, atualizado_em = ? WHERE id = ?",
            (agora, int(item_id)),
        )
        conn.commit()
