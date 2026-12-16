import os
import gc
import csv
import json
import sys
import time
import queue
import hashlib
import argparse
import threading
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox, filedialog

from playwright.sync_api import sync_playwright
from src.config import (
    DATA_DIR,
    REPORTS_DIR,
    LOGS_DIR,
    WHATSAPP_SESSION_DIR,
    ERP_SESSION_DIR,
    BACKUP_ESPELHO_DIR,
    MODO_TESTE,
    AUTO_INICIAR_CONTINUO,
    LIMITE_NOTAS_POR_EXECUCAO,
    INTERVALO_MONITORAMENTO_SEGUNDOS,
    INTERVALO_CONCILIACAO_MINUTOS,
    INTERVALO_RELATORIO_MINUTOS,
    LIMITE_RECHECAGEM_HORAS,
    ERP_URL,
    ERP_USUARIO,
    ERP_SENHA,
    WHATSAPP_ALERTA,
    WHATSAPP_ALERTAS_REGRAS,
    TIPOS_ALERTA_WHATSAPP,
    CHAVES_TIPOS_ALERTA,
    WHATSAPP_CHAT_ALVO,
    WHATSAPP_IGNORAR,
    WHATSAPP_AVISOS_REGRAS,
    WHATSAPP_AVISOS_HORARIOS,
    WHATSAPP_AVISOS_DESTINO,
    EMAIL_SMTP_HOST,
    EMAIL_SMTP_PORT,
    EMAIL_REMETENTE,
    EMAIL_SENHA,
    EMAIL_DESTINATARIO,
    parsear_regras_alertas,
    serializar_regras_alertas,
    obter_destinos_por_tipo_alerta,
    formatar_resumo_regras_alertas,
    parsear_avisos_grupo,
    serializar_avisos_grupo,
    parsear_horarios_fixos,
    normalizar_hora_hhmm,
    formatar_resumo_avisos_grupo,
    salvar_env,
)
import src.database as db_mod
from src.database import (
    init_db,
    obter_resumo_estatisticas,
    obter_notas_pendentes,
    obter_notas_por_status,
    inserir_nota,
    atualizar_status_nota,
    gerar_id_unico,
    get_connection,
    reprocessar_erros,
    reabrir_nota_por_numero,
    excluir_nota_por_numero,
    excluir_nota_por_id,
    compactar_wal,
    enfileirar_pendencia_whatsapp,
    obter_pendencias_whatsapp,
    remover_pendencia_whatsapp,
    registrar_tentativa_pendencia_whatsapp,
)
from src.resilience import (
    InstanciaUnicaLock,
    HeartbeatMonitor,
    NotificadorEmailEmergencia,
    limpar_cache_chromium_seguro,
    escrever_json_atomico,
)
from src.reporter import remover_nota_do_relatorio, registrar_nota_lancada, listar_resumo_relatorio
from src.erp import ERPLancador
from src.whatsapp import WhatsAppMonitor, obter_mensagem_resposta_grupo
from src.backup import executar_backup
from src.updater import (
    obter_versao_local,
    verificar_atualizacao,
    baixar_e_aplicar_atualizacao,
    reiniciar_aplicacao,
)
from src.diagnostics import (
    classificar_severidade_linha,
    eh_linha_erro_ou_aviso,
    limpar_logs_antigos,
    gravar_linhas_disco,
    registrar_excecao_log,
    instalar_hooks_globais,
)
from main import etapa_capturar_whatsapp, etapa_lancar_erp, etapa_confirmar_whatsapp, zerar_checkpoint_whatsapp


class RedirecionadorTexto:
    """Redireciona stdout e stderr para a GUI e persiste em logs diários (geral + erros)."""
    def __init__(
        self,
        fila_texto: queue.Queue,
        log_dir: Path = LOGS_DIR,
        dias_retencao: int = 15,
        dias_retencao_erros: int = 30,
    ):
        self.fila_texto = fila_texto
        self.log_dir = log_dir
        self.dias_retencao = dias_retencao
        self.dias_retencao_erros = dias_retencao_erros
        self._lock = threading.Lock()
        self._buffer_linha = ""
        self._ultimo_dia_limpeza: Optional[str] = None
        self._em_gravacao = False

    def _limpar_logs_antigos(self, hoje_str: str) -> None:
        if self._ultimo_dia_limpeza == hoje_str:
            return
        self._ultimo_dia_limpeza = hoje_str
        limpar_logs_antigos(self.log_dir, "lancador_*.log", self.dias_retencao)
        limpar_logs_antigos(self.log_dir, "erros_*.log", self.dias_retencao_erros)

    def _gravar_em_disco(self, texto: str) -> None:
        if self._em_gravacao:
            return
        self._em_gravacao = True
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            agora = datetime.now()
            hoje_str = agora.strftime("%Y-%m-%d")
            self._limpar_logs_antigos(hoje_str)

            self._buffer_linha += texto
            if "\n" not in self._buffer_linha:
                return

            linhas = self._buffer_linha.split("\n")
            self._buffer_linha = linhas.pop()
            hora_prefix = agora.strftime("%H:%M:%S")

            linhas_geral = []
            linhas_erros = []
            for linha in linhas:
                formatada = f"[{hora_prefix}] {linha}\n" if linha else "\n"
                linhas_geral.append(formatada)
                if linha and eh_linha_erro_ou_aviso(linha):
                    linhas_erros.append(formatada)

            if linhas_geral:
                gravar_linhas_disco(self.log_dir / f"lancador_{hoje_str}.log", linhas_geral, fsync=False)
            if linhas_erros:
                gravar_linhas_disco(self.log_dir / f"erros_{hoje_str}.log", linhas_erros, fsync=True)
        except Exception:
            pass
        finally:
            self._em_gravacao = False

    def write(self, texto):
        self.fila_texto.put(texto)
        with self._lock:
            self._gravar_em_disco(str(texto))

    def flush(self):
        with self._lock:
            if self._buffer_linha:
                self._gravar_em_disco("\n")


class ToolTip:
    """Exibe balão explicativo ao passar o mouse sobre botões, campos ou cartões."""

    def __init__(self, widget: tk.Misc, texto: str, atraso_ms: int = 350):
        self.widget = widget
        self.texto = texto
        self.atraso_ms = atraso_ms
        self._after_id: Optional[str] = None
        self._janela: Optional[tk.Toplevel] = None

        widget.bind("<Enter>", self._agendar, add="+")
        widget.bind("<Leave>", self._ocultar, add="+")
        widget.bind("<ButtonPress>", self._ocultar, add="+")
        widget.bind("<FocusOut>", self._ocultar, add="+")
        widget.bind("<Destroy>", self._ocultar, add="+")

    def _agendar(self, _evento=None) -> None:
        self._cancelar_agendamento()
        if not self.texto:
            return
        self._after_id = self.widget.after(self.atraso_ms, self._exibir)

    def _cancelar_agendamento(self) -> None:
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _exibir(self) -> None:
        if self._janela is not None or not self.texto:
            return
        try:
            x = self.widget.winfo_rootx() + 12
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
            tw = tk.Toplevel(self.widget)
            tw.wm_overrideredirect(True)
            try:
                tw.wm_attributes("-topmost", True)
            except Exception:
                pass

            lbl = tk.Label(
                tw,
                text=self.texto,
                justify=tk.LEFT,
                background="#212529",
                foreground="#f8f9fa",
                relief=tk.SOLID,
                borderwidth=1,
                padx=8,
                pady=5,
                font=("Arial", 9),
                wraplength=330,
            )
            lbl.pack()
            tw.update_idletasks()

            larg_tela = tw.winfo_screenwidth()
            alt_tela = tw.winfo_screenheight()
            larg_tw = tw.winfo_reqwidth()
            alt_tw = tw.winfo_reqheight()
            if x + larg_tw > larg_tela - 10:
                x = max(10, larg_tela - larg_tw - 10)
            if y + alt_tw > alt_tela - 10:
                y = max(10, self.widget.winfo_rooty() - alt_tw - 6)

            tw.wm_geometry(f"+{x}+{y}")
            self._janela = tw
        except Exception:
            self._janela = None

    def _ocultar(self, _evento=None) -> None:
        self._cancelar_agendamento()
        if self._janela is not None:
            try:
                self._janela.destroy()
            except Exception:
                pass
            self._janela = None


class App(tk.Tk):
    def __init__(self):
        super().__init__()

        init_db()

        self.title("Lançador de Notas Fiscais - Painel de Controle")
        self.geometry("1100x650")
        self.minsize(960, 480)

        # Variáveis de controle
        self.thread_execucao = None
        self.evento_parar = threading.Event()
        self.fila_logs = queue.Queue()
        self.esta_executando = False

        # Variáveis da Central ERP & Acesso
        self.var_erp_url = tk.StringVar(value=ERP_URL)
        self.var_erp_usuario = tk.StringVar(value=ERP_USUARIO)
        self.var_erp_senha = tk.StringVar(value=ERP_SENHA)
        self.mostrar_senha = False

        # Variáveis para Notificações (múltiplos destinatários e filtros) e Exclusões no WhatsApp
        self._regras_alerta_lock = threading.Lock()
        self._regras_alerta_cache = parsear_regras_alertas(WHATSAPP_ALERTAS_REGRAS, WHATSAPP_ALERTA)
        self.var_whatsapp_alerta_resumo = tk.StringVar(
            value=formatar_resumo_regras_alertas(self._regras_alerta_cache)
        )
        self._avisos_grupo_lock = threading.Lock()
        self._avisos_grupo_cache = parsear_avisos_grupo(WHATSAPP_AVISOS_REGRAS)
        self._avisos_horarios_cache = parsear_horarios_fixos(WHATSAPP_AVISOS_HORARIOS)
        self._avisos_destino_cache = WHATSAPP_AVISOS_DESTINO
        self.var_whatsapp_avisos_resumo = tk.StringVar(
            value=formatar_resumo_avisos_grupo(
                self._avisos_grupo_cache,
                self._avisos_horarios_cache,
                self._avisos_destino_cache,
            )
        )
        self.var_whatsapp_chat = tk.StringVar(value=WHATSAPP_CHAT_ALVO)
        self.var_whatsapp_ignorar = tk.StringVar(value=WHATSAPP_IGNORAR)
        self._chat_alvo_cache = WHATSAPP_CHAT_ALVO
        self._ignorar_cache = WHATSAPP_IGNORAR
        self.var_whatsapp_chat.trace_add("write", lambda *_: setattr(self, "_chat_alvo_cache", self.var_whatsapp_chat.get().strip()))
        self.var_whatsapp_ignorar.trace_add("write", lambda *_: setattr(self, "_ignorar_cache", self.var_whatsapp_ignorar.get().strip()))

        # Variável para Teste Individual de Nota
        self.var_nota_teste = tk.StringVar(value="")

        # Variáveis de Execução
        self.var_modo_teste = tk.BooleanVar(value=MODO_TESTE)
        self.var_auto_iniciar = tk.BooleanVar(value=AUTO_INICIAR_CONTINUO)
        self.var_backup_espelho = tk.StringVar(value=BACKUP_ESPELHO_DIR)
        self.var_limite_notas = tk.IntVar(value=LIMITE_NOTAS_POR_EXECUCAO)
        self.var_intervalo = tk.IntVar(value=INTERVALO_MONITORAMENTO_SEGUNDOS)
        self._limite_cache = max(1, LIMITE_NOTAS_POR_EXECUCAO)
        self._intervalo_cache = max(1, INTERVALO_MONITORAMENTO_SEGUNDOS)
        self._intervalo_conciliacao_cache = INTERVALO_CONCILIACAO_MINUTOS
        self._intervalo_relatorio_cache = INTERVALO_RELATORIO_MINUTOS
        self._limite_rechecagem_horas_cache = LIMITE_RECHECAGEM_HORAS
        self._erros_reabertos_auto = set()
        self.var_intervalo_conciliacao = tk.IntVar(value=INTERVALO_CONCILIACAO_MINUTOS)
        self.var_intervalo_relatorio = tk.IntVar(value=INTERVALO_RELATORIO_MINUTOS)
        self.var_limite_rechecagem_horas = tk.IntVar(value=LIMITE_RECHECAGEM_HORAS)

        # Variáveis e caches thread-safe para E-mail de Emergência (SMTP)
        self.var_email_host = tk.StringVar(value=EMAIL_SMTP_HOST)
        self.var_email_porta = tk.IntVar(value=EMAIL_SMTP_PORT)
        self.var_email_remetente = tk.StringVar(value=EMAIL_REMETENTE)
        self.var_email_senha = tk.StringVar(value=EMAIL_SENHA)
        self.var_email_destinatario = tk.StringVar(value=EMAIL_DESTINATARIO)
        self.mostrar_senha_email = False
        self._email_host_cache = EMAIL_SMTP_HOST
        self._email_porta_cache = EMAIL_SMTP_PORT
        self._email_remetente_cache = EMAIL_REMETENTE
        self._email_senha_cache = EMAIL_SENHA
        self._email_destinatario_cache = EMAIL_DESTINATARIO
        self.var_email_host.trace_add("write", lambda *_: setattr(self, "_email_host_cache", self.var_email_host.get().strip()))
        self.var_email_porta.trace_add("write", lambda *_: self._atualizar_cache_int("_email_porta_cache", self.var_email_porta, minimo=1))
        self.var_email_remetente.trace_add("write", lambda *_: setattr(self, "_email_remetente_cache", self.var_email_remetente.get().strip()))
        self.var_email_senha.trace_add("write", lambda *_: setattr(self, "_email_senha_cache", self.var_email_senha.get().strip()))
        self.var_email_destinatario.trace_add("write", lambda *_: setattr(self, "_email_destinatario_cache", self.var_email_destinatario.get().strip()))

        self.heartbeat = HeartbeatMonitor(caminho=DATA_DIR / "heartbeat.json", limite_segundos=480)
        self.notificador_email = NotificadorEmailEmergencia(cooldown_segundos=1800)
        self.evento_reciclar_forcado = threading.Event()
        self.var_limite_notas.trace_add(
            "write",
            lambda *_: self._atualizar_cache_int("_limite_cache", self.var_limite_notas, minimo=1),
        )
        self.var_intervalo.trace_add(
            "write",
            lambda *_: self._atualizar_cache_int("_intervalo_cache", self.var_intervalo, minimo=1),
        )
        self.var_intervalo_conciliacao.trace_add(
            "write",
            lambda *_: self._atualizar_cache_int("_intervalo_conciliacao_cache", self.var_intervalo_conciliacao),
        )
        self.var_intervalo_relatorio.trace_add(
            "write",
            lambda *_: self._atualizar_cache_int("_intervalo_relatorio_cache", self.var_intervalo_relatorio),
        )
        self.var_limite_rechecagem_horas.trace_add(
            "write",
            lambda *_: self._atualizar_cache_int("_limite_rechecagem_horas_cache", self.var_limite_rechecagem_horas),
        )

        # Informações de Versão e Auto-Update
        self.info_versao = obter_versao_local()
        self.versao_atual = self.info_versao.get("versao", "1.0.0")

        # Redirecionar prints do Python para os logs da janela e capturar falhas não tratadas
        self.stdout_original = sys.stdout
        self.stderr_original = sys.stderr
        redirecionador = RedirecionadorTexto(self.fila_logs)
        sys.stdout = redirecionador
        sys.stderr = redirecionador
        instalar_hooks_globais(LOGS_DIR)

        self._construir_interface()
        self._agendar_metricas()
        self._processar_fila_logs()

        if getattr(db_mod, "BANCO_FOI_RESTAURADO", False):
            threading.Thread(
                target=lambda: self._enviar_email_emergencia(
                    "⚠️ Lançador de Notas: Banco Restaurado Automaticamente",
                    "O banco local notas.db apresentou corrupção ao iniciar e foi restaurado "
                    "automaticamente a partir do backup mais recente em backups/.",
                    chave_cooldown="banco_restaurado",
                    forcar=True,
                ),
                daemon=True,
            ).start()

        self.protocol("WM_DELETE_WINDOW", self._ao_fechar)

    def _tip(self, widget: tk.Misc, texto: str) -> None:
        """Associa um balão explicativo (tooltip) ao widget informado."""
        ToolTip(widget, texto)

    def _construir_interface(self):
        # 1. Barra de Status Superior (sempre visível)
        frame_status = ttk.Frame(self, padding=(15, 8))
        frame_status.pack(fill=tk.X)

        self.lbl_status_circulo = tk.Label(frame_status, text="●", font=("Arial", 16), fg="#dc3545")
        self.lbl_status_circulo.pack(side=tk.LEFT, padx=(0, 6))

        self.lbl_status_texto = ttk.Label(
            frame_status,
            text="Automação Parada",
            font=("Arial", 12, "bold"),
        )
        self.lbl_status_texto.pack(side=tk.LEFT)

        self.lbl_status_zap = tk.Label(
            frame_status,
            text="",
            font=("Arial", 9, "bold"),
            padx=8,
            pady=2,
        )
        self.lbl_status_zap.pack(side=tk.LEFT, padx=(12, 0))

        self.btn_atualizar = ttk.Button(
            frame_status,
            text="🔄 Verificar Atualizações",
            command=self._checar_atualizacoes_gui,
        )
        self.btn_atualizar.pack(side=tk.RIGHT)
        self._tip(
            self.btn_atualizar,
            "Verifica no GitHub se existe versão mais nova e aplica mantendo banco, .env e relatórios.",
        )

        self.lbl_versao = tk.Label(
            frame_status,
            text=f"v{self.versao_atual}",
            font=("Arial", 9, "bold"),
            fg="#495057",
            bg="#e9ecef",
            padx=8,
            pady=2,
            relief=tk.GROOVE,
        )
        self.lbl_versao.pack(side=tk.RIGHT, padx=(0, 10))
        self._tip(self.lbl_versao, "Versão atual instalada neste computador.")

        # 2. Abas principais: Operação (uso diário) e Configurações & Avançado
        notebook = ttk.Notebook(self)
        notebook.pack(fill=tk.BOTH, expand=True, padx=12, pady=(0, 10))
        self.notebook = notebook

        aba_operacao = ttk.Frame(notebook, padding=(8, 8))
        aba_config = ttk.Frame(notebook, padding=(10, 10))
        notebook.add(aba_operacao, text=" 📊 Operação ")
        notebook.add(aba_config, text=" ⚙️ Configurações & Avançado ")

        # ================= ABA 1: OPERAÇÃO =================
        frame_ctrl = ttk.LabelFrame(aba_operacao, text=" Controle & Teste Rápido ", padding=8)
        frame_ctrl.pack(fill=tk.X, pady=(0, 6))

        frame_ctrl_linha = ttk.Frame(frame_ctrl)
        frame_ctrl_linha.pack(fill=tk.X)

        self.btn_iniciar = tk.Button(
            frame_ctrl_linha,
            text="▶ Iniciar Contínuo",
            bg="#28a745",
            fg="white",
            font=("Arial", 10, "bold"),
            padx=10,
            pady=3,
            command=self._iniciar_continuo,
        )
        self.btn_iniciar.pack(side=tk.LEFT, padx=(0, 6))
        self._tip(
            self.btn_iniciar,
            "Inicia o monitoramento contínuo: lê novas notas no WhatsApp e lança automaticamente no ERP.",
        )

        self.btn_parar = tk.Button(
            frame_ctrl_linha,
            text="⏹ Parar",
            bg="#dc3545",
            fg="white",
            font=("Arial", 10, "bold"),
            padx=10,
            pady=3,
            state=tk.DISABLED,
            command=self._parar,
        )
        self.btn_parar.pack(side=tk.LEFT, padx=(0, 12))
        self._tip(
            self.btn_parar,
            "Solicita parada segura ao terminar a nota atual e gera backup automático ao encerrar.",
        )

        chk_teste = ttk.Checkbutton(
            frame_ctrl_linha,
            text="Navegador Visível",
            variable=self.var_modo_teste,
            command=self._salvar_configuracoes_interface,
        )
        chk_teste.pack(side=tk.LEFT, padx=(0, 12))
        self._tip(
            chk_teste,
            "Marcado: mostra as janelas do WhatsApp e ERP na tela.\nDesmarcado: roda oculto em segundo plano.",
        )

        ttk.Label(frame_ctrl_linha, text="Limite:").pack(side=tk.LEFT, padx=(0, 2))
        spn_limite = ttk.Spinbox(frame_ctrl_linha, from_=1, to=100, width=4, textvariable=self.var_limite_notas)
        spn_limite.pack(side=tk.LEFT, padx=(0, 10))
        self._tip(spn_limite, "Máximo de notas lançadas por ciclo antes de rechecar o WhatsApp.")

        ttk.Label(frame_ctrl_linha, text="Intervalo (s):").pack(side=tk.LEFT, padx=(0, 2))
        spn_intervalo = ttk.Spinbox(frame_ctrl_linha, from_=5, to=300, width=4, textvariable=self.var_intervalo)
        spn_intervalo.pack(side=tk.LEFT, padx=(0, 10))
        self._tip(spn_intervalo, "Tempo de espera (em segundos) entre cada varredura do WhatsApp.")

        # Lado direito: Teste individual + Reabrir NF
        self.btn_reabrir_nota = tk.Button(
            frame_ctrl_linha,
            text="♻️ Reabrir",
            bg="#6c757d",
            fg="white",
            font=("Arial", 9, "bold"),
            padx=8,
            pady=2,
            command=self._reabrir_nota_manual,
        )
        self.btn_reabrir_nota.pack(side=tk.RIGHT)
        self._tip(
            self.btn_reabrir_nota,
            "Recoloca a NF digitada ao lado na fila como Pendente (zera tentativas) para reprocessar no próximo ciclo.",
        )

        self.btn_testar_nota = tk.Button(
            frame_ctrl_linha,
            text="🧪 Testar",
            bg="#007bff",
            fg="white",
            font=("Arial", 9, "bold"),
            padx=8,
            pady=2,
            command=self._executar_teste_nota_manual,
        )
        self.btn_testar_nota.pack(side=tk.RIGHT, padx=(0, 4))
        self._tip(
            self.btn_testar_nota,
            "Executa na hora um teste isolado de lançamento no ERP apenas para a NF digitada ao lado.",
        )

        ent_nota_teste = ttk.Entry(frame_ctrl_linha, textvariable=self.var_nota_teste, width=11, font=("Menlo", 9))
        ent_nota_teste.pack(side=tk.RIGHT, padx=(0, 6))
        self._tip(ent_nota_teste, "Digite o número da nota fiscal para testar ou reabrir na fila.")
        ttk.Label(frame_ctrl_linha, text="NF:").pack(side=tk.RIGHT, padx=(8, 4))

        # Painel de Métricas (2 linhas limpas + cartões clicáveis para abrir CSV)
        frame_metricas = ttk.LabelFrame(aba_operacao, text=" Métricas & Relatórios ", padding=8)
        frame_metricas.pack(fill=tk.X, pady=(0, 6))

        frame_cards_l1 = ttk.Frame(frame_metricas)
        frame_cards_l1.pack(fill=tk.X, pady=(0, 4))

        self.card_pendentes = self._criar_card(
            frame_cards_l1, "Pendentes", "0", "#007bff",
            dica="Notas na fila aguardando lançamento ou nova tentativa automática.",
        )
        self.card_lancadas = self._criar_card(
            frame_cards_l1, "Lançadas", "0", "#28a745",
            arquivo_relatorio="notas_lancadas.csv",
            dica="Notas importadas com sucesso no ERP.\nClique para abrir notas_lancadas.csv.",
        )
        self.card_duplicadas = self._criar_card(
            frame_cards_l1, "Duplicadas", "0", "#fd7e14",
            arquivo_relatorio="duplicidades.csv",
            dica="Notas que já estavam lançadas no ERP (aba Importadas).\nClique para abrir duplicidades.csv.",
        )
        self.card_inexistentes = self._criar_card(
            frame_cards_l1, "Inexistentes", "0", "#e83e8c",
            arquivo_relatorio="notas_inexistentes.csv",
            dica="Notas não localizadas no filtro do ERP após 2 tentativas.\nClique para abrir notas_inexistentes.csv.",
        )
        self.card_erros = self._criar_card(
            frame_cards_l1, "Outros Erros", "0", "#dc3545",
            arquivo_relatorio="outros_erros.csv",
            dica="Falhas técnicas ou rejeições inesperadas após 3 tentativas.\nClique para abrir outros_erros.csv.",
        )

        frame_cards_l2 = ttk.Frame(frame_metricas)
        frame_cards_l2.pack(fill=tk.X)

        self.card_sem_cadastro = self._criar_card(
            frame_cards_l2, "s/ Cadastro", "0", "#6f42c1",
            arquivo_relatorio="produtos_sem_cadastro.csv",
            dica="Notas com produto sem cadastro no ERP (recebem baixa automática após lançamento manual).\nClique para abrir produtos_sem_cadastro.csv.",
        )
        self.card_controlados = self._criar_card(
            frame_cards_l2, "💊 Controlados", "0", "#17a2b8",
            arquivo_relatorio="medicamentos_controlados.csv",
            dica="Notas com medicamento controlado/MS pendente (abortadas para lançamento manual).\nClique para abrir medicamentos_controlados.csv.",
        )
        self.card_sem_boleto = self._criar_card(
            frame_cards_l2, "⚠️ s/ Boletos", "0", "#d39e00",
            arquivo_relatorio="notas_sem_boleto.csv",
            dica="Notas lançadas cujo Contas a Pagar ficou sem duplicatas.\nClique para abrir notas_sem_boleto.csv.",
        )
        self.card_boletos_div = self._criar_card(
            frame_cards_l2, "💰 Boletos Div (>R$7)", "0", "#c82333",
            arquivo_relatorio="boletos_divergentes.csv",
            dica="Notas em que o boleto veio R$ 7,00+ acima do valor da NF.\nClique para abrir boletos_divergentes.csv.",
        )

        # Coluna compacta de ações das métricas ao lado da 2ª fileira
        frame_acoes_metricas = ttk.Frame(frame_cards_l2, padding=(6, 0, 0, 0))
        frame_acoes_metricas.pack(side=tk.RIGHT, fill=tk.Y)

        self.btn_conferir_sem_cad = tk.Button(
            frame_acoes_metricas,
            text="🔍 Conferir Pendentes Manuais",
            bg="#f8f9fa",
            fg="#6f42c1",
            font=("Arial", 8, "bold"),
            relief=tk.GROOVE,
            padx=8,
            pady=2,
            command=self._conferir_sem_cadastro_manual,
        )
        self.btn_conferir_sem_cad.pack(fill=tk.X, pady=(0, 2))
        self._tip(
            self.btn_conferir_sem_cad,
            "Consulta no ERP (Importadas) se notas de 's/ Cadastro' ou 'Controlados' já foram lançadas manualmente e dá baixa automática.",
        )

        frame_acoes_b2 = ttk.Frame(frame_acoes_metricas)
        frame_acoes_b2.pack(fill=tk.X)

        btn_reprocessar_erros = tk.Button(
            frame_acoes_b2,
            text="🔄 Reprocessar Erros",
            bg="#f8f9fa",
            fg="#0d6efd",
            font=("Arial", 8, "bold"),
            relief=tk.GROOVE,
            padx=6,
            pady=2,
            command=self._reprocessar_erros,
        )
        btn_reprocessar_erros.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 3))
        self._tip(
            btn_reprocessar_erros,
            "Devolve todas as notas em 'Outros Erros' para a fila Pendente tentando lançar novamente.",
        )

        btn_limpar_inconsistencias = tk.Button(
            frame_acoes_b2,
            text="🧹 Limpar",
            bg="#f8f9fa",
            fg="#dc3545",
            font=("Arial", 8, "bold"),
            relief=tk.GROOVE,
            padx=6,
            pady=2,
            command=self._limpar_inconsistencias,
        )
        btn_limpar_inconsistencias.pack(side=tk.LEFT, expand=True, fill=tk.X)
        self._tip(
            btn_limpar_inconsistencias,
            "Zera Duplicadas, Inexistentes, Outros Erros e Boletos.\nPreserva Lançadas, Pendentes, s/ Cadastro e Controlados mesmo com o robô rodando.",
        )

        # Área Dividida: Fila de Pendentes (Esquerda) e Logs de Execução (Direita)
        frame_paineis = ttk.Frame(aba_operacao)
        frame_paineis.pack(fill=tk.BOTH, expand=True)

        frame_fila = ttk.LabelFrame(frame_paineis, text=" 📋 Fila de Notas Pendentes ", padding=8)
        frame_fila.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 8))

        frame_rodape_fila = ttk.Frame(frame_fila)
        frame_rodape_fila.pack(side=tk.BOTTOM, fill=tk.X, pady=(6, 0))
        self.lbl_info_fila = ttk.Label(frame_rodape_fila, text="Total na fila: 0", font=("Arial", 9, "italic"))
        self.lbl_info_fila.pack(side=tk.LEFT)
        btn_remover_fila = ttk.Button(
            frame_rodape_fila,
            text="🗑️ Remover",
            command=self._remover_pendente_selecionada,
        )
        btn_remover_fila.pack(side=tk.RIGHT)
        self._tip(
            btn_remover_fila,
            "Remove da fila local a nota selecionada acima (útil para números capturados por engano).",
        )
        self._pendentes_ids_visiveis = []

        self.list_pendentes = tk.Listbox(
            frame_fila,
            font=("Menlo", 10),
            bg="#ffffff",
            fg="#212529",
            selectbackground="#007bff",
            selectforeground="#ffffff",
            relief=tk.FLAT,
            bd=1,
            height=10,
        )
        self.list_pendentes.bind("<Delete>", lambda _e: self._remover_pendente_selecionada())
        scrollbar_fila = ttk.Scrollbar(frame_fila, orient=tk.VERTICAL, command=self.list_pendentes.yview)
        self.list_pendentes.config(yscrollcommand=scrollbar_fila.set)
        scrollbar_fila.pack(side=tk.RIGHT, fill=tk.Y)
        self.list_pendentes.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        frame_logs = ttk.LabelFrame(frame_paineis, text=" 📜 Terminal de Logs ", padding=8)
        frame_logs.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)

        frame_rodape_logs = ttk.Frame(frame_logs)
        frame_rodape_logs.pack(side=tk.BOTTOM, fill=tk.X, pady=(6, 0))

        btn_abrir_relatorios = ttk.Button(
            frame_rodape_logs,
            text="📂 Pasta reports/",
            command=self._abrir_pasta_relatorios,
        )
        btn_abrir_relatorios.pack(side=tk.LEFT, padx=(0, 6))
        self._tip(btn_abrir_relatorios, "Abre a pasta com todos os relatórios CSV e prints de erro.")

        btn_log_erros = ttk.Button(
            frame_rodape_logs,
            text="⚠️ Log de Erros",
            command=self._abrir_log_erros,
        )
        btn_log_erros.pack(side=tk.LEFT, padx=(0, 6))
        self._tip(btn_log_erros, "Abre o arquivo de erros de hoje (data/logs/erros_AAAA-MM-DD.log) ou a pasta de logs.")

        btn_backup = ttk.Button(
            frame_rodape_logs,
            text="💾 Backup Agora",
            command=lambda: executar_backup(),
        )
        btn_backup.pack(side=tk.LEFT, padx=(0, 6))
        self._tip(btn_backup, "Gera imediatamente um backup .zip do banco de dados, relatórios e logs de erro.")

        btn_limpar_logs = ttk.Button(
            frame_rodape_logs,
            text="🧹 Limpar Tela",
            command=lambda: self.txt_logs.delete("1.0", tk.END),
        )
        btn_limpar_logs.pack(side=tk.RIGHT)
        self._tip(btn_limpar_logs, "Limpa apenas o texto visível deste terminal (o log em disco continua salvo).")

        self.txt_logs = scrolledtext.ScrolledText(
            frame_logs,
            wrap=tk.WORD,
            bg="#1e1e1e",
            fg="#dcdcdc",
            insertbackground="white",
            font=("Menlo", 9),
            height=10,
        )
        self.txt_logs.tag_config("erro", foreground="#ff6b6b")
        self.txt_logs.tag_config("aviso", foreground="#ffd166")
        self.txt_logs.tag_config("sucesso", foreground="#6ee7b7")
        self.txt_logs.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        # ================= ABA 2: CONFIGURAÇÕES & AVANÇADO =================
        frame_erp = ttk.LabelFrame(aba_config, text=" 🔗 Central ERP & Acesso ", padding=6)
        frame_erp.pack(fill=tk.X, pady=(0, 5))

        frame_url = ttk.Frame(frame_erp)
        frame_url.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(frame_url, text="Link do ERP:", width=17).pack(side=tk.LEFT)
        ent_url = ttk.Entry(frame_url, textvariable=self.var_erp_url, font=("Menlo", 9))
        ent_url.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._tip(ent_url, "Endereço completo da tela de login do ERP (SGFPOD).")

        frame_cred = ttk.Frame(frame_erp)
        frame_cred.pack(fill=tk.X)
        ttk.Label(frame_cred, text="Usuário ERP:", width=17).pack(side=tk.LEFT)
        ent_user = ttk.Entry(frame_cred, textvariable=self.var_erp_usuario, width=12)
        ent_user.pack(side=tk.LEFT, padx=(0, 12))
        self._tip(ent_user, "Código/usuário de acesso ao ERP.")

        ttk.Label(frame_cred, text="Senha:").pack(side=tk.LEFT, padx=(0, 4))
        self.ent_pass = ttk.Entry(frame_cred, textvariable=self.var_erp_senha, width=14, show="*")
        self.ent_pass.pack(side=tk.LEFT, padx=(0, 4))
        self._tip(self.ent_pass, "Senha do usuário no ERP (salva localmente no .env).")

        self.btn_ver_senha = ttk.Button(
            frame_cred,
            text="👁",
            width=3,
            command=self._alternar_visibilidade_senha,
        )
        self.btn_ver_senha.pack(side=tk.LEFT)
        self._tip(self.btn_ver_senha, "Mostra ou oculta a senha do ERP.")

        frame_zap = ttk.LabelFrame(aba_config, text=" 📱 WhatsApp, Filtros & Notificações ", padding=6)
        frame_zap.pack(fill=tk.X, pady=(0, 5))

        frame_z1 = ttk.Frame(frame_zap)
        frame_z1.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(frame_z1, text="WhatsApp Alertas:", width=17).pack(side=tk.LEFT)
        ent_zap_alerta = ttk.Entry(
            frame_z1,
            textvariable=self.var_whatsapp_alerta_resumo,
            width=28,
            font=("Menlo", 9),
            state="readonly",
        )
        ent_zap_alerta.pack(side=tk.LEFT, padx=(0, 6))
        self._tip(
            ent_zap_alerta,
            "Resumo dos destinatários configurados para alertas e relatório periódico.\nUse o botão ao lado para adicionar múltiplos números e escolher os tipos de alerta.",
        )

        btn_config_alertas = ttk.Button(
            frame_z1,
            text="⚙️ Configurar...",
            command=self._abrir_gerenciador_alertas_whatsapp,
        )
        btn_config_alertas.pack(side=tk.LEFT, padx=(0, 12))
        self._tip(
            btn_config_alertas,
            "Adicione um ou mais números/contatos e marque exatamente quais alertas cada um recebe.",
        )

        ttk.Label(frame_z1, text="Grupo Exclusivo:").pack(side=tk.LEFT, padx=(0, 4))
        ent_zap_grupo = ttk.Entry(frame_z1, textvariable=self.var_whatsapp_chat, font=("Menlo", 9))
        ent_zap_grupo.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._tip(
            ent_zap_grupo,
            "Nome do grupo/chat específico para monitorar.\nDeixe vazio para ler todas as conversas com mensagens novas.",
        )

        frame_z2 = ttk.Frame(frame_zap)
        frame_z2.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(frame_z2, text="Ignorar Grupos:", width=17).pack(side=tk.LEFT)
        ent_zap_ignorar = ttk.Entry(frame_z2, textvariable=self.var_whatsapp_ignorar, font=("Menlo", 9))
        ent_zap_ignorar.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._tip(
            ent_zap_ignorar,
            "Nomes ou partes de nomes separados por vírgula que o robô deve ignorar totalmente (ex: Diretoria, Faturamento).",
        )

        frame_z3 = ttk.Frame(frame_zap)
        frame_z3.pack(fill=tk.X)
        ttk.Label(frame_z3, text="Avisos no Grupo:", width=17).pack(side=tk.LEFT)
        ent_zap_avisos = ttk.Entry(
            frame_z3,
            textvariable=self.var_whatsapp_avisos_resumo,
            font=("Menlo", 9),
            state="readonly",
        )
        ent_zap_avisos.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self._tip(
            ent_zap_avisos,
            "Mensagens de aviso enviadas automaticamente em rodízio nos horários fixos configurados.",
        )

        btn_config_avisos = ttk.Button(
            frame_z3,
            text="📢 Avisos no Grupo...",
            command=self._abrir_gerenciador_avisos_grupo,
        )
        btn_config_avisos.pack(side=tk.RIGHT)
        self._tip(
            btn_config_avisos,
            "Cadastre avisos com formatação e emojis do WhatsApp e defina os horários fixos de disparo.",
        )

        frame_temporizadores = ttk.LabelFrame(aba_config, text=" ⏱️ Temporizadores Automáticos (em tempo real) ", padding=6)
        frame_temporizadores.pack(fill=tk.X, pady=(0, 5))

        frame_t1 = ttk.Frame(frame_temporizadores)
        frame_t1.pack(fill=tk.X, pady=(0, 4))

        ttk.Label(frame_t1, text="Conferir Pendências (min):").pack(side=tk.LEFT, padx=(0, 6))
        spn_conciliacao = ttk.Spinbox(
            frame_t1,
            from_=0,
            to=1440,
            width=5,
            textvariable=self.var_intervalo_conciliacao,
            command=self._salvar_configuracoes_interface,
        )
        spn_conciliacao.pack(side=tk.LEFT, padx=(0, 18))
        self._tip(
            spn_conciliacao,
            "Intervalo (em minutos) para checar no ERP notas em s/ Cadastro, Controlados, Inexistentes e Outros Erros.\nDigite 0 para desativar.",
        )

        ttk.Label(frame_t1, text="Relatório WhatsApp (min):").pack(side=tk.LEFT, padx=(0, 6))
        spn_relatorio = ttk.Spinbox(
            frame_t1,
            from_=0,
            to=1440,
            width=5,
            textvariable=self.var_intervalo_relatorio,
            command=self._salvar_configuracoes_interface,
        )
        spn_relatorio.pack(side=tk.LEFT, padx=(0, 18))
        self._tip(
            spn_relatorio,
            "Intervalo (em minutos) para enviar o resumo consolidado de pendências no WhatsApp de Alertas.\nDigite 0 para desativar.",
        )

        ttk.Label(frame_t1, text="Rechecagem Inexist./Erros (h):").pack(side=tk.LEFT, padx=(0, 6))
        spn_rechecagem = ttk.Spinbox(
            frame_t1,
            from_=0,
            to=720,
            width=5,
            textvariable=self.var_limite_rechecagem_horas,
            command=self._salvar_configuracoes_interface,
        )
        spn_rechecagem.pack(side=tk.LEFT)
        self._tip(
            spn_rechecagem,
            "Janela máxima (em horas) para continuar conferindo notas em 'Inexistentes' e 'Outros Erros'.\nPadrão: 48h. Digite 0 para conferir sem limite de tempo.",
        )

        for spn in (spn_limite, spn_intervalo, spn_conciliacao, spn_relatorio, spn_rechecagem):
            spn.bind("<FocusOut>", lambda _e: self._salvar_configuracoes_interface())

        frame_email = ttk.LabelFrame(aba_config, text=" 📧 E-mail de Emergência (SMTP — Opcional) ", padding=6)
        frame_email.pack(fill=tk.X, pady=(0, 5))

        frame_e1 = ttk.Frame(frame_email)
        frame_e1.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(frame_e1, text="Servidor SMTP:", width=17).pack(side=tk.LEFT)
        ent_email_host = ttk.Entry(frame_e1, textvariable=self.var_email_host, width=20, font=("Menlo", 9))
        ent_email_host.pack(side=tk.LEFT, padx=(0, 8))
        self._tip(ent_email_host, "Servidor SMTP para envio (ex: smtp.gmail.com, smtp.office365.com).")

        ttk.Label(frame_e1, text="Porta:").pack(side=tk.LEFT, padx=(0, 4))
        ent_email_porta = ttk.Entry(frame_e1, textvariable=self.var_email_porta, width=6, font=("Menlo", 9))
        ent_email_porta.pack(side=tk.LEFT, padx=(0, 12))
        self._tip(ent_email_porta, "Porta SMTP (normalmente 587 para TLS ou 465 para SSL).")

        ttk.Label(frame_e1, text="Destinatário:").pack(side=tk.LEFT, padx=(0, 4))
        ent_email_dest = ttk.Entry(frame_e1, textvariable=self.var_email_destinatario, font=("Menlo", 9))
        ent_email_dest.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._tip(ent_email_dest, "E-mail que receberá avisos críticos (QR Code necessário, ERP offline >15m, travamento).")

        frame_e2 = ttk.Frame(frame_email)
        frame_e2.pack(fill=tk.X)
        ttk.Label(frame_e2, text="E-mail Remetente:", width=17).pack(side=tk.LEFT)
        ent_email_rem = ttk.Entry(frame_e2, textvariable=self.var_email_remetente, width=26, font=("Menlo", 9))
        ent_email_rem.pack(side=tk.LEFT, padx=(0, 10))
        self._tip(ent_email_rem, "Conta de e-mail usada para enviar os alertas.")

        ttk.Label(frame_e2, text="Senha App:").pack(side=tk.LEFT, padx=(0, 4))
        self.ent_email_pass = ttk.Entry(frame_e2, textvariable=self.var_email_senha, width=16, show="*")
        self.ent_email_pass.pack(side=tk.LEFT, padx=(0, 4))
        self._tip(
            self.ent_email_pass,
            "Senha da conta ou Senha de App (recomendado no Gmail).\nSalva localmente no arquivo .env.",
        )

        btn_ver_senha_email = ttk.Button(
            frame_e2,
            text="👁",
            width=3,
            command=self._alternar_visibilidade_senha_email,
        )
        btn_ver_senha_email.pack(side=tk.LEFT, padx=(0, 10))
        self._tip(btn_ver_senha_email, "Mostra ou oculta a senha do e-mail.")

        self.btn_testar_email = ttk.Button(
            frame_e2,
            text="🧪 Testar E-mail",
            command=self._testar_email_emergencia,
        )
        self.btn_testar_email.pack(side=tk.RIGHT)
        self._tip(self.btn_testar_email, "Envia um e-mail de teste agora para validar as configurações SMTP.")

        frame_resiliencia = ttk.LabelFrame(aba_config, text=" ☁️ Backup Espelho & Auto-Início ", padding=6)
        frame_resiliencia.pack(fill=tk.X, pady=(0, 5))

        ttk.Label(frame_resiliencia, text="Pasta Espelho:", width=17).pack(side=tk.LEFT)
        ent_espelho = ttk.Entry(frame_resiliencia, textvariable=self.var_backup_espelho, font=("Menlo", 9))
        ent_espelho.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self._tip(
            ent_espelho,
            "Pasta sincronizada na nuvem/rede (Google Drive, OneDrive) para receber cópia automática dos backups .zip.",
        )

        btn_escolher_espelho = ttk.Button(
            frame_resiliencia,
            text="📂 Escolher...",
            command=self._escolher_pasta_espelho,
        )
        btn_escolher_espelho.pack(side=tk.LEFT, padx=(0, 12))
        self._tip(btn_escolher_espelho, "Seleciona a pasta espelho no computador.")

        chk_auto_iniciar = ttk.Checkbutton(
            frame_resiliencia,
            text="Auto-iniciar ao abrir",
            variable=self.var_auto_iniciar,
            command=self._salvar_configuracoes_interface,
        )
        chk_auto_iniciar.pack(side=tk.RIGHT)
        self._tip(
            chk_auto_iniciar,
            "Inicia o monitoramento contínuo automaticamente 3s após abrir o aplicativo (ideal com o Agendador do Windows).",
        )

        for widget in (
            ent_url,
            ent_user,
            self.ent_pass,
            ent_zap_grupo,
            ent_zap_ignorar,
            ent_email_host,
            ent_email_porta,
            ent_email_dest,
            ent_email_rem,
            self.ent_email_pass,
            ent_espelho,
        ):
            widget.bind("<FocusOut>", lambda _e: self._salvar_configuracoes_interface())

        frame_ferramentas = ttk.LabelFrame(aba_config, text=" 🛠️ Execução Manual & Manutenção ", padding=6)
        frame_ferramentas.pack(fill=tk.X)

        self.btn_ciclo_unico = ttk.Button(
            frame_ferramentas,
            text="Ciclo Único",
            command=self._executar_ciclo_unico,
        )
        self.btn_ciclo_unico.pack(side=tk.LEFT, padx=(0, 8))
        self._tip(
            self.btn_ciclo_unico,
            "Executa exatamente 1 rodada completa (WhatsApp -> ERP -> Confirmações) e para automaticamente.",
        )

        self.btn_apenas_zap = ttk.Button(
            frame_ferramentas,
            text="Apenas WhatsApp",
            command=self._executar_apenas_zap,
        )
        self.btn_apenas_zap.pack(side=tk.LEFT, padx=(0, 8))
        self._tip(self.btn_apenas_zap, "Lê as mensagens do WhatsApp e enfileira notas sem abrir o ERP.")

        self.btn_abrir_zap = ttk.Button(
            frame_ferramentas,
            text="📱 Abrir Sessão WhatsApp",
            command=self._abrir_sessao_whatsapp,
        )
        self.btn_abrir_zap.pack(side=tk.LEFT, padx=(0, 8))
        self._tip(
            self.btn_abrir_zap,
            "Abre o navegador na sessão do WhatsApp Web apenas para visualizar ou ler QR Code (não lê nem enfileira notas).",
        )

        self.btn_apenas_erp = ttk.Button(
            frame_ferramentas,
            text="Apenas Lançar ERP",
            command=self._executar_apenas_erp,
        )
        self.btn_apenas_erp.pack(side=tk.LEFT, padx=(0, 8))
        self._tip(self.btn_apenas_erp, "Processa no ERP apenas as notas que já estão na fila local.")

        btn_zerar = ttk.Button(
            frame_ferramentas,
            text="🔄 Zerar Checkpoint",
            command=self._zerar_checkpoint,
        )
        btn_zerar.pack(side=tk.RIGHT)
        self._tip(
            btn_zerar,
            "Redefine o marco zero do WhatsApp para agora, ignorando mensagens anteriores ao reiniciar.",
        )

    def _checar_atualizacoes_gui(self):
        """Verifica se há novas versões no GitHub e aplica a atualização de forma segura."""
        self.btn_atualizar.config(state=tk.DISABLED, text="⏳ Checando...")

        def aplicar_em_segundo_plano(url_zip: str, nova: str):
            sucesso = baixar_e_aplicar_atualizacao(url_zip)

            def finalizar():
                self.btn_atualizar.config(state=tk.NORMAL, text="🔄 Verificar Atualizações")
                if sucesso:
                    messagebox.showinfo(
                        "Atualização Concluída",
                        f"O sistema foi atualizado com sucesso para a v{nova}!\n\n"
                        f"O aplicativo será reiniciado agora.",
                    )
                    reiniciar_aplicacao()
                else:
                    messagebox.showerror(
                        "Erro na Atualização",
                        "Não foi possível concluir a atualização. Consulte os logs na tela para mais detalhes.",
                    )

            self.after(0, finalizar)

        def tarefa():
            try:
                print("[Auto-Updater] Verificando atualizações no GitHub...")
                resultado = verificar_atualizacao()

                def processar_resultado():
                    self.btn_atualizar.config(state=tk.NORMAL, text="🔄 Verificar Atualizações")
                    if resultado.get("disponivel"):
                        nova = resultado.get("nova_versao")
                        atual = resultado.get("versao_atual")
                        desc = resultado.get("descricao")
                        url_zip = resultado.get("url_zip")

                        confirmar = messagebox.askyesno(
                            "Nova Versão Disponível!",
                            f"Uma nova versão foi encontrada no GitHub!\n\n"
                            f"• Versão Atual: v{atual}\n"
                            f"• Nova Versão: v{nova}\n\n"
                            f"Novidades:\n{desc}\n\n"
                            f"Deseja baixar e aplicar a atualização agora?\n"
                            f"(Seus dados, senhas e relatórios serão 100% preservados)",
                        )
                        if confirmar:
                            print(f"[Auto-Updater] Baixando e aplicando a versão v{nova}...")
                            self.btn_atualizar.config(state=tk.DISABLED, text="⏳ Atualizando...")
                            threading.Thread(
                                target=aplicar_em_segundo_plano,
                                args=(url_zip, nova),
                                daemon=True,
                            ).start()
                    else:
                        motivo = resultado.get("motivo", "Você já está utilizando a versão mais recente.")
                        messagebox.showinfo("Verificação de Atualizações", motivo)

                self.after(0, processar_resultado)
            except Exception as e:
                print(f"[Auto-Updater] Erro ao verificar atualizações: {e}")

                def mostrar_erro(err=e):
                    self.btn_atualizar.config(state=tk.NORMAL, text="🔄 Verificar Atualizações")
                    messagebox.showerror("Erro", f"Falha ao verificar atualizações: {err}")

                self.after(0, mostrar_erro)

        threading.Thread(target=tarefa, daemon=True).start()

    def _alternar_visibilidade_senha(self):
        if self.mostrar_senha:
            self.ent_pass.config(show="*")
            self.mostrar_senha = False
        else:
            self.ent_pass.config(show="")
            self.mostrar_senha = True

    def _alternar_visibilidade_senha_email(self):
        if self.mostrar_senha_email:
            self.ent_email_pass.config(show="*")
            self.mostrar_senha_email = False
        else:
            self.ent_email_pass.config(show="")
            self.mostrar_senha_email = True

    def _escolher_pasta_espelho(self):
        pasta = filedialog.askdirectory(title="Selecionar Pasta Espelho para Backups (ex: Google Drive / OneDrive)")
        if pasta:
            self.var_backup_espelho.set(pasta)
            self._salvar_configuracoes_interface()

    def _obter_regras_alerta_atual(self) -> list:
        """Retorna cópia thread-safe das regras de destinatários de alerta."""
        with self._regras_alerta_lock:
            return [dict(r, tipos=list(r.get("tipos") or [])) for r in self._regras_alerta_cache]

    def _definir_regras_alerta(self, novas_regras: list) -> None:
        """Atualiza em memória o cache de alertas e o resumo exibido na interface."""
        regras_limpas = parsear_regras_alertas(serializar_regras_alertas(novas_regras))
        with self._regras_alerta_lock:
            self._regras_alerta_cache = regras_limpas
        self.var_whatsapp_alerta_resumo.set(formatar_resumo_regras_alertas(regras_limpas))

    def _abrir_gerenciador_alertas_whatsapp(self):
        """Abre janela para gerenciar múltiplos números e tipos de alertas individuais."""
        dlg = tk.Toplevel(self)
        dlg.title("Destinatários e Tipos de Alertas — WhatsApp")
        dlg.geometry("760x490")
        dlg.minsize(660, 440)
        dlg.transient(self)
        dlg.grab_set()

        self.update_idletasks()
        x = self.winfo_rootx() + max(20, (self.winfo_width() - 760) // 2)
        y = self.winfo_rooty() + max(20, (self.winfo_height() - 490) // 2)
        dlg.geometry(f"+{x}+{y}")

        regras_edicao = self._obter_regras_alerta_atual()
        indice_edicao = [None]
        mapa_titulos = {chave: titulo for chave, titulo, _ in TIPOS_ALERTA_WHATSAPP}

        container = ttk.Frame(dlg, padding=12)
        container.pack(fill=tk.BOTH, expand=True)

        # 1. Formulário Adicionar / Editar
        frame_form = ttk.LabelFrame(container, text=" Adicionar ou Editar Destinatário ", padding=10)
        frame_form.pack(fill=tk.X, pady=(0, 8))

        row_top = ttk.Frame(frame_form)
        row_top.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(row_top, text="Número ou Contato:").pack(side=tk.LEFT, padx=(0, 6))
        var_dest = tk.StringVar()
        ent_dest = ttk.Entry(row_top, textvariable=var_dest, width=30, font=("Menlo", 10))
        ent_dest.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))
        self._tip(ent_dest, "Digite o número com DDI+DDD (ex: 5599984152031) ou nome exato do contato/grupo no WhatsApp.")

        var_ativo = tk.BooleanVar(value=True)
        chk_ativo = ttk.Checkbutton(row_top, text="Ativo", variable=var_ativo)
        chk_ativo.pack(side=tk.LEFT, padx=(0, 10))

        row_hor = ttk.Frame(frame_form)
        row_hor.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(row_hor, text="Horário de envio (HH:MM):").pack(side=tk.LEFT, padx=(0, 6))
        ttk.Label(row_hor, text="das").pack(side=tk.LEFT, padx=(0, 4))
        var_hora_ini = tk.StringVar()
        ent_hora_ini = ttk.Entry(row_hor, textvariable=var_hora_ini, width=7, font=("Menlo", 10))
        ent_hora_ini.pack(side=tk.LEFT, padx=(0, 8))
        ttk.Label(row_hor, text="até").pack(side=tk.LEFT, padx=(0, 4))
        var_hora_fim = tk.StringVar()
        ent_hora_fim = ttk.Entry(row_hor, textvariable=var_hora_fim, width=7, font=("Menlo", 10))
        ent_hora_fim.pack(side=tk.LEFT, padx=(0, 8))
        ttk.Label(row_hor, text="(deixe vazio para receber 24h)", foreground="#666").pack(side=tk.LEFT)
        self._tip(ent_hora_ini, "Hora inicial do expediente (ex: 08:00). Fora desse horário, este contato não recebe alertas.")
        self._tip(ent_hora_fim, "Hora final do expediente (ex: 18:00). Deixe ambos vazios para enviar a qualquer hora.")

        frame_checks_hdr = ttk.Frame(frame_form)
        frame_checks_hdr.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(frame_checks_hdr, text="Quais alertas este contato deve receber:").pack(side=tk.LEFT)

        var_tipos = {chave: tk.BooleanVar(value=True) for chave, _, _ in TIPOS_ALERTA_WHATSAPP}

        def marcar_todos(estado: bool):
            for v in var_tipos.values():
                v.set(estado)

        ttk.Button(frame_checks_hdr, text="Desmarcar Todos", command=lambda: marcar_todos(False)).pack(side=tk.RIGHT, padx=(4, 0))
        ttk.Button(frame_checks_hdr, text="Marcar Todos", command=lambda: marcar_todos(True)).pack(side=tk.RIGHT)

        frame_checks = ttk.Frame(frame_form)
        frame_checks.pack(fill=tk.X, pady=(2, 6))
        for idx, (chave, titulo, desc) in enumerate(TIPOS_ALERTA_WHATSAPP):
            chk = ttk.Checkbutton(frame_checks, text=titulo, variable=var_tipos[chave])
            chk.grid(row=idx // 3, column=idx % 3, sticky="w", padx=(0, 18), pady=2)
            self._tip(chk, desc)

        def limpar_formulario():
            indice_edicao[0] = None
            var_dest.set("")
            var_ativo.set(True)
            var_hora_ini.set("")
            var_hora_fim.set("")
            marcar_todos(True)
            for item in tree.selection():
                tree.selection_remove(item)
            ent_dest.focus_set()

        def atualizar_tabela():
            tree.delete(*tree.get_children())
            for i, regra in enumerate(regras_edicao):
                tipos = regra.get("tipos") or []
                if len(tipos) == len(CHAVES_TIPOS_ALERTA):
                    desc_tipos = f"Todos ({len(tipos)}/{len(CHAVES_TIPOS_ALERTA)})"
                elif not tipos:
                    desc_tipos = "Nenhum selecionado"
                else:
                    desc_tipos = ", ".join(mapa_titulos.get(k, k) for k in tipos)
                status_txt = "Ativo" if regra.get("ativo", True) else "Pausado"
                ini_r = regra.get("hora_inicio") or ""
                fim_r = regra.get("hora_fim") or ""
                horario_txt = f"{ini_r} - {fim_r}" if ini_r and fim_r else "24h"
                tree.insert("", tk.END, iid=str(i), values=(regra["destino"], status_txt, horario_txt, desc_tipos))

        def aplicar_formulario(silencioso: bool = False) -> bool:
            destino = var_dest.get().strip()
            if not destino:
                if not silencioso:
                    messagebox.showwarning("Campo Vazio", "Informe o número com DDI+DDD ou o nome do contato.", parent=dlg)
                return False

            ini_raw = var_hora_ini.get().strip()
            fim_raw = var_hora_fim.get().strip()
            ini_norm = normalizar_hora_hhmm(ini_raw)
            fim_norm = normalizar_hora_hhmm(fim_raw)
            if bool(ini_raw) != bool(fim_raw):
                messagebox.showwarning(
                    "Horário Incompleto",
                    "Preencha tanto o horário inicial quanto o final (ex: 08:00 até 18:00), ou deixe ambos vazios para 24h.",
                    parent=dlg,
                )
                return False
            if (ini_raw and not ini_norm) or (fim_raw and not fim_norm):
                messagebox.showwarning(
                    "Horário Inválido",
                    "Informe os horários no formato HH:MM (ex: 08:00 e 18:00).",
                    parent=dlg,
                )
                return False

            tipos_sel = [k for k in CHAVES_TIPOS_ALERTA if var_tipos[k].get()]
            if var_ativo.get() and not tipos_sel:
                messagebox.showwarning(
                    "Nenhum Alerta Marcado",
                    "Marque pelo menos um tipo de alerta para este destinatário (ou desmarque 'Ativo' para pausá-lo).",
                    parent=dlg,
                )
                return False

            novo_item = {
                "destino": destino,
                "ativo": bool(var_ativo.get()),
                "tipos": tipos_sel,
                "hora_inicio": ini_norm,
                "hora_fim": fim_norm,
            }
            idx_dup = next(
                (i for i, r in enumerate(regras_edicao) if r["destino"].strip().lower() == destino.lower()),
                None,
            )

            idx_atual = indice_edicao[0]
            if idx_atual is not None and 0 <= idx_atual < len(regras_edicao):
                if idx_dup is not None and idx_dup != idx_atual:
                    messagebox.showwarning("Contato Duplicado", f"O contato '{destino}' já está na lista.", parent=dlg)
                    return False
                regras_edicao[idx_atual] = novo_item
            elif idx_dup is not None:
                regras_edicao[idx_dup] = novo_item
            else:
                regras_edicao.append(novo_item)

            atualizar_tabela()
            limpar_formulario()
            return True

        ttk.Button(row_top, text="Limpar", command=limpar_formulario).pack(side=tk.RIGHT)
        ttk.Button(row_top, text="➕ Adicionar / Atualizar", command=aplicar_formulario).pack(side=tk.RIGHT, padx=(0, 6))

        # 2. Lista de destinatários configurados
        frame_lista = ttk.LabelFrame(container, text=" Destinatários Configurados (clique em um item para editar) ", padding=8)
        frame_lista.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        cols = ("destino", "status", "horario", "alertas")
        tree = ttk.Treeview(frame_lista, columns=cols, show="headings", height=6, selectmode="browse")
        tree.heading("destino", text="Número / Contato")
        tree.heading("status", text="Status")
        tree.heading("horario", text="Horário")
        tree.heading("alertas", text="Alertas Recebidos")
        tree.column("destino", width=165, minwidth=110)
        tree.column("status", width=70, minwidth=65, anchor="center")
        tree.column("horario", width=110, minwidth=90, anchor="center")
        tree.column("alertas", width=345, minwidth=180)

        scroll = ttk.Scrollbar(frame_lista, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

        def ao_selecionar(_event=None):
            sel = tree.selection()
            if not sel:
                return
            idx = int(sel[0])
            if not (0 <= idx < len(regras_edicao)):
                return
            regra = regras_edicao[idx]
            indice_edicao[0] = idx
            var_dest.set(regra["destino"])
            var_ativo.set(bool(regra.get("ativo", True)))
            var_hora_ini.set(regra.get("hora_inicio") or "")
            var_hora_fim.set(regra.get("hora_fim") or "")
            tipos_item = set(regra.get("tipos") or [])
            for k, v in var_tipos.items():
                v.set(k in tipos_item)

        tree.bind("<<TreeviewSelect>>", ao_selecionar)

        def remover_selecionado():
            sel = tree.selection()
            if not sel:
                messagebox.showinfo("Seleção", "Selecione um destinatário na tabela para remover.", parent=dlg)
                return
            idx = int(sel[0])
            if 0 <= idx < len(regras_edicao):
                regras_edicao.pop(idx)
                atualizar_tabela()
                limpar_formulario()

        # 3. Rodapé de ações
        frame_rodape = ttk.Frame(container)
        frame_rodape.pack(fill=tk.X)

        ttk.Button(frame_rodape, text="🗑️ Remover Selecionado", command=remover_selecionado).pack(side=tk.LEFT)

        def salvar_e_fechar():
            if var_dest.get().strip():
                if not aplicar_formulario(silencioso=True):
                    return
            self._definir_regras_alerta(regras_edicao)
            self._salvar_configuracoes_interface()
            print(f"[Painel] Alertas WhatsApp configurados: {self.var_whatsapp_alerta_resumo.get()}")
            dlg.destroy()

        ttk.Button(frame_rodape, text="💾 Salvar e Aplicar", command=salvar_e_fechar).pack(side=tk.RIGHT)
        ttk.Button(frame_rodape, text="Cancelar", command=dlg.destroy).pack(side=tk.RIGHT, padx=(0, 8))

        atualizar_tabela()
        ent_dest.focus_set()

    def _obter_config_avisos_atual(self) -> tuple:
        """Retorna cópia thread-safe (avisos, horarios, destino) dos avisos programados."""
        with self._avisos_grupo_lock:
            avisos = [dict(a) for a in self._avisos_grupo_cache]
            horarios = list(self._avisos_horarios_cache)
            destino = str(self._avisos_destino_cache or "")
        return avisos, horarios, destino

    def _definir_config_avisos(self, avisos: list, horarios_raw: str, destino: str) -> None:
        """Atualiza em memória a configuração dos avisos programados e o resumo na aba."""
        avisos_limpos = parsear_avisos_grupo(serializar_avisos_grupo(avisos))
        horarios_limpos = parsear_horarios_fixos(horarios_raw)
        destino_limpo = (destino or "").strip()
        with self._avisos_grupo_lock:
            self._avisos_grupo_cache = avisos_limpos
            self._avisos_horarios_cache = horarios_limpos
            self._avisos_destino_cache = destino_limpo
        self.var_whatsapp_avisos_resumo.set(
            formatar_resumo_avisos_grupo(avisos_limpos, horarios_limpos, destino_limpo)
        )

    def _abrir_gerenciador_avisos_grupo(self):
        """Abre janela para cadastrar avisos periódicos do WhatsApp com formatação e horários fixos."""
        dlg = tk.Toplevel(self)
        dlg.title("Avisos Programados no Grupo — WhatsApp")
        dlg.geometry("780x560")
        dlg.minsize(680, 480)
        dlg.transient(self)
        dlg.grab_set()

        self.update_idletasks()
        x = self.winfo_rootx() + max(20, (self.winfo_width() - 780) // 2)
        y = self.winfo_rooty() + max(20, (self.winfo_height() - 560) // 2)
        dlg.geometry(f"+{x}+{y}")

        avisos_atuais, horarios_atuais, destino_atual = self._obter_config_avisos_atual()
        avisos_edicao = []
        for a in avisos_atuais:
            copia = dict(a)
            if not copia.get("horarios") and horarios_atuais:
                copia["horarios"] = list(horarios_atuais)
            avisos_edicao.append(copia)
        indice_edicao = [None]

        container = ttk.Frame(dlg, padding=12)
        container.pack(fill=tk.BOTH, expand=True)

        # 1. Destino
        frame_cfg = ttk.LabelFrame(container, text=" Destino dos Avisos (tolerância de 15 min por horário) ", padding=8)
        frame_cfg.pack(fill=tk.X, pady=(0, 8))

        row_d = ttk.Frame(frame_cfg)
        row_d.pack(fill=tk.X)
        ttk.Label(row_d, text="Grupo/Chat (opcional):", width=24).pack(side=tk.LEFT)
        var_destino = tk.StringVar(value=destino_atual)
        ent_destino = ttk.Entry(row_d, textvariable=var_destino, font=("Menlo", 10))
        ent_destino.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._tip(
            ent_destino,
            "Deixe vazio para usar automaticamente o 'Grupo Exclusivo' configurado na aba Configurações.",
        )

        # 2. Editor de Mensagem com horários individuais, formatação e emojis
        frame_ed = ttk.LabelFrame(container, text=" Adicionar ou Editar Mensagem de Aviso ", padding=8)
        frame_ed.pack(fill=tk.X, pady=(0, 8))

        row_hor_ed = ttk.Frame(frame_ed)
        row_hor_ed.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(row_hor_ed, text="Horários desta mensagem (HH:MM):", width=29).pack(side=tk.LEFT)
        var_horarios_msg = tk.StringVar()
        ent_horarios_msg = ttk.Entry(row_hor_ed, textvariable=var_horarios_msg, font=("Menlo", 10))
        ent_horarios_msg.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._tip(
            ent_horarios_msg,
            "Horários exclusivos desta mensagem separados por vírgula (ex: 09:00, 14:30). Cada horário dispara 1x por dia.",
        )

        barra_fmt = ttk.Frame(frame_ed)
        barra_fmt.pack(fill=tk.X, pady=(0, 4))
        var_ativo = tk.BooleanVar(value=True)
        ttk.Checkbutton(barra_fmt, text="Ativo", variable=var_ativo).pack(side=tk.LEFT, padx=(0, 12))

        txt_msg = scrolledtext.ScrolledText(frame_ed, height=4, wrap=tk.WORD, font=("Arial", 10))

        def envolver_selecao(marcador: str):
            try:
                if txt_msg.tag_ranges(tk.SEL):
                    inicio, fim = txt_msg.index(tk.SEL_FIRST), txt_msg.index(tk.SEL_LAST)
                    selecionado = txt_msg.get(inicio, fim)
                    txt_msg.delete(inicio, fim)
                    txt_msg.insert(inicio, f"{marcador}{selecionado}{marcador}")
                    return
            except Exception:
                pass
            txt_msg.insert(tk.INSERT, f"{marcador}texto{marcador}")
            txt_msg.focus_set()

        def inserir_texto(trecho: str):
            txt_msg.insert(tk.INSERT, trecho)
            txt_msg.focus_set()

        ttk.Button(barra_fmt, text="*N*", width=4, command=lambda: envolver_selecao("*")).pack(side=tk.LEFT, padx=(0, 3))
        ttk.Button(barra_fmt, text="_I_", width=4, command=lambda: envolver_selecao("_")).pack(side=tk.LEFT, padx=(0, 3))
        ttk.Button(barra_fmt, text="~S~", width=4, command=lambda: envolver_selecao("~")).pack(side=tk.LEFT, padx=(0, 8))
        for em in ("📢", "⚠️", "✅", "⏰", "📌", "💊"):
            ttk.Button(barra_fmt, text=em, width=3, command=lambda e=em: inserir_texto(e + " ")).pack(side=tk.LEFT, padx=(0, 2))

        txt_msg.pack(fill=tk.X, pady=(0, 6))

        def limpar_editor():
            indice_edicao[0] = None
            txt_msg.delete("1.0", tk.END)
            var_horarios_msg.set("")
            var_ativo.set(True)
            for item in tree.selection():
                tree.selection_remove(item)
            txt_msg.focus_set()

        def atualizar_tabela():
            tree.delete(*tree.get_children())
            for i, av in enumerate(avisos_edicao):
                status_txt = "Ativo" if av.get("ativo", True) else "Pausado"
                hrs_txt = ", ".join(av.get("horarios") or []) or "Sem horário"
                preview = " ".join(str(av.get("texto", "")).splitlines()).strip()
                if len(preview) > 80:
                    preview = preview[:77] + "..."
                tree.insert("", tk.END, iid=str(i), values=(i + 1, status_txt, hrs_txt, preview))

        def aplicar_editor(silencioso: bool = False) -> bool:
            texto = txt_msg.get("1.0", tk.END).replace("\r\n", "\n").strip()
            if not texto:
                if not silencioso:
                    messagebox.showwarning("Aviso Vazio", "Digite o texto do aviso antes de adicionar.", parent=dlg)
                return False
            horarios_raw = var_horarios_msg.get().strip()
            horarios_validos = parsear_horarios_fixos(horarios_raw)
            if horarios_raw and not horarios_validos:
                messagebox.showwarning(
                    "Horários Inválidos",
                    "Informe horários no formato HH:MM separados por vírgula (ex: 09:00, 14:30).",
                    parent=dlg,
                )
                return False
            item = {"texto": texto, "horarios": horarios_validos, "ativo": bool(var_ativo.get())}
            idx_atual = indice_edicao[0]
            if idx_atual is not None and 0 <= idx_atual < len(avisos_edicao):
                avisos_edicao[idx_atual] = item
            else:
                avisos_edicao.append(item)
            atualizar_tabela()
            limpar_editor()
            return True

        row_btns_ed = ttk.Frame(frame_ed)
        row_btns_ed.pack(fill=tk.X)
        ttk.Button(row_btns_ed, text="➕ Adicionar / Atualizar", command=aplicar_editor).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row_btns_ed, text="Limpar", command=limpar_editor).pack(side=tk.LEFT)

        # 3. Lista de mensagens com horários individuais
        frame_lista = ttk.LabelFrame(container, text=" Mensagens Cadastradas (clique para editar; cada uma dispara nos seus horários) ", padding=8)
        frame_lista.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        cols = ("ordem", "status", "horarios", "texto")
        tree = ttk.Treeview(frame_lista, columns=cols, show="headings", height=5, selectmode="browse")
        tree.heading("ordem", text="#")
        tree.heading("status", text="Status")
        tree.heading("horarios", text="Horários")
        tree.heading("texto", text="Mensagem")
        tree.column("ordem", width=40, minwidth=35, anchor="center")
        tree.column("status", width=70, minwidth=65, anchor="center")
        tree.column("horarios", width=150, minwidth=110, anchor="center")
        tree.column("texto", width=440, minwidth=200)

        scroll = ttk.Scrollbar(frame_lista, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

        def ao_selecionar(_event=None):
            sel = tree.selection()
            if not sel:
                return
            idx = int(sel[0])
            if not (0 <= idx < len(avisos_edicao)):
                return
            av = avisos_edicao[idx]
            indice_edicao[0] = idx
            txt_msg.delete("1.0", tk.END)
            txt_msg.insert("1.0", av.get("texto", ""))
            var_horarios_msg.set(", ".join(av.get("horarios") or []))
            var_ativo.set(bool(av.get("ativo", True)))

        tree.bind("<<TreeviewSelect>>", ao_selecionar)

        def remover_selecionado():
            sel = tree.selection()
            if not sel:
                messagebox.showinfo("Seleção", "Selecione uma mensagem na tabela para remover.", parent=dlg)
                return
            idx = int(sel[0])
            if 0 <= idx < len(avisos_edicao):
                avisos_edicao.pop(idx)
                atualizar_tabela()
                limpar_editor()

        # 4. Rodapé
        frame_rodape = ttk.Frame(container)
        frame_rodape.pack(fill=tk.X)

        ttk.Button(frame_rodape, text="🗑️ Remover Selecionada", command=remover_selecionado).pack(side=tk.LEFT, padx=(0, 8))

        def testar_envio_agora():
            texto_teste = txt_msg.get("1.0", tk.END).replace("\r\n", "\n").strip()
            if not texto_teste:
                ativos = [a["texto"] for a in avisos_edicao if a.get("ativo", True) and str(a.get("texto", "")).strip()]
                if ativos:
                    texto_teste = ativos[0]
            if not texto_teste:
                messagebox.showwarning(
                    "Sem Mensagem",
                    "Digite um aviso no editor ou cadastre pelo menos 1 aviso ativo antes de testar.",
                    parent=dlg,
                )
                return

            destino_teste = var_destino.get().strip() or (self._chat_alvo_cache or "").strip()
            if not destino_teste:
                messagebox.showwarning(
                    "Sem Destino",
                    "Informe 'Grupo/Chat (opcional)' ou configure o 'Grupo Exclusivo' antes de testar.",
                    parent=dlg,
                )
                return

            # Atualiza configuração em memória antes de enviar para o leitor do robô ignorar a mensagem
            avisos_temp = list(avisos_edicao)
            if not any(a.get("texto") == texto_teste for a in avisos_temp):
                avisos_temp.append(
                    {
                        "texto": texto_teste,
                        "horarios": parsear_horarios_fixos(var_horarios_msg.get().strip()),
                        "ativo": True,
                    }
                )
            self._definir_config_avisos(avisos_temp, "", var_destino.get())

            if self.esta_executando:
                enfileirar_pendencia_whatsapp("alerta", destino_teste, mensagem=texto_teste)
                print(f"[WhatsApp - Teste Aviso] Aviso enfileirado para envio no próximo ciclo em '{destino_teste}'.")
                messagebox.showinfo(
                    "Teste Agendado",
                    f"A automação já está rodando.\nO aviso de teste foi enviado para a fila e sairá em '{destino_teste}' no próximo ciclo!",
                    parent=dlg,
                )
                return

            btn_testar_aviso.config(state=tk.DISABLED, text="⏳ Enviando...")
            headless_atual = not self.var_modo_teste.get()
            ignorar_atual = self._ignorar_cache
            chat_alvo_atual = self._chat_alvo_cache

            def tarefa_teste():
                ok = False
                erro_msg = ""
                try:
                    with WhatsAppMonitor(
                        headless=headless_atual,
                        chats_ignorar=ignorar_atual,
                        chat_alvo=chat_alvo_atual,
                        avisos_grupo=avisos_temp,
                    ) as zap_teste:
                        if zap_teste.abrir_e_garantir_login():
                            ok = bool(zap_teste.enviar_alerta(destino_teste, texto_teste))
                        else:
                            erro_msg = "WhatsApp não autenticou (verifique o QR Code)."
                except Exception as exc:
                    erro_msg = str(exc)

                def finalizar():
                    if dlg.winfo_exists():
                        btn_testar_aviso.config(state=tk.NORMAL, text="🧪 Testar Envio Agora")
                        pai_msg = dlg
                    else:
                        pai_msg = self
                    if ok:
                        messagebox.showinfo("Teste Enviado", f"Aviso enviado com sucesso para '{destino_teste}'!", parent=pai_msg)
                    else:
                        messagebox.showerror(
                            "Falha no Teste",
                            erro_msg or f"Não foi possível enviar o aviso para '{destino_teste}'.",
                            parent=pai_msg,
                        )

                self.after(0, finalizar)

            threading.Thread(target=tarefa_teste, daemon=True).start()

        btn_testar_aviso = ttk.Button(frame_rodape, text="🧪 Testar Envio Agora", command=testar_envio_agora)
        btn_testar_aviso.pack(side=tk.LEFT)
        self._tip(btn_testar_aviso, "Envia imediatamente o texto do editor (ou o primeiro aviso ativo) para validar formatação e emojis.")

        def salvar_e_fechar():
            if txt_msg.get("1.0", tk.END).strip():
                if not aplicar_editor(silencioso=False):
                    return
            self._definir_config_avisos(avisos_edicao, "", var_destino.get())
            self._salvar_configuracoes_interface()
            print(f"[Painel] Avisos no grupo atualizados: {self.var_whatsapp_avisos_resumo.get()}")
            dlg.destroy()

        ttk.Button(frame_rodape, text="💾 Salvar e Aplicar", command=salvar_e_fechar).pack(side=tk.RIGHT)
        ttk.Button(frame_rodape, text="Cancelar", command=dlg.destroy).pack(side=tk.RIGHT, padx=(0, 8))

        atualizar_tabela()
        txt_msg.focus_set()

    def _enviar_email_emergencia(
        self,
        assunto: str,
        corpo: str,
        chave_cooldown: Optional[str] = None,
        forcar: bool = False,
    ) -> tuple:
        """Envia alerta por e-mail SMTP usando os caches thread-safe atuais."""
        host = self._email_host_cache
        porta = self._email_porta_cache
        remetente = self._email_remetente_cache
        senha = self._email_senha_cache
        destinatario = self._email_destinatario_cache
        if not remetente or not senha or not destinatario:
            return False, "E-mail não configurado."

        ok, msg = self.notificador_email.enviar_email(
            assunto=assunto,
            corpo=corpo,
            host=host,
            porta=porta,
            remetente=remetente,
            senha=senha,
            destinatario=destinatario,
            chave_cooldown=chave_cooldown,
            forcar=forcar,
        )
        if ok:
            print(f"[E-mail Emergência] 📧 Alerta enviado para {destinatario}: {assunto}")
        elif msg not in ("Em período de cooldown.", "Configuração de e-mail incompleta."):
            print(f"[E-mail Emergência - Aviso] {msg}")
        return ok, msg

    def _testar_email_emergencia(self):
        self._salvar_configuracoes_interface()
        if not self._email_remetente_cache or not self._email_senha_cache or not self._email_destinatario_cache:
            messagebox.showwarning(
                "E-mail Incompleto",
                "Preencha Servidor SMTP, Porta, E-mail Remetente, Senha App e Destinatário antes de testar.",
            )
            return

        self.btn_testar_email.config(state=tk.DISABLED, text="⏳ Enviando...")

        def tarefa():
            ok, detalhe = self._enviar_email_emergencia(
                assunto="✅ Teste de Alerta — Lançador de Notas",
                corpo=(
                    "Este é um e-mail de teste do Lançador de Notas.\n\n"
                    "Se você recebeu esta mensagem, o canal reserva de emergência "
                    "(QR Code necessário, ERP offline ou travamento) está funcionando!"
                ),
                forcar=True,
            )

            def finalizar():
                self.btn_testar_email.config(state=tk.NORMAL, text="🧪 Testar E-mail")
                if ok:
                    messagebox.showinfo("Sucesso", f"E-mail de teste enviado para {self._email_destinatario_cache}!")
                else:
                    messagebox.showerror("Falha no Envio", detalhe)

            self.after(0, finalizar)

        threading.Thread(target=tarefa, daemon=True).start()

    def _criar_card(self, pai, titulo, valor_inicial, cor_destaque, arquivo_relatorio=None, dica=None):
        bg_padrao = "#f8f9fa"
        bg_hover = "#e9ecef"
        frame = tk.Frame(
            pai,
            relief=tk.GROOVE,
            bd=1,
            padx=6,
            pady=4,
            bg=bg_padrao,
            cursor="hand2" if arquivo_relatorio else "",
        )
        frame.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=3)

        titulo_exibido = f"{titulo} ↗" if arquivo_relatorio else titulo
        lbl_tit = tk.Label(frame, text=titulo_exibido, font=("Arial", 8, "bold"), fg="#495057", bg=bg_padrao)
        lbl_tit.pack()

        lbl_val = tk.Label(frame, text=valor_inicial, font=("Arial", 15, "bold"), fg=cor_destaque, bg=bg_padrao)
        lbl_val.pack(pady=(1, 1))

        if arquivo_relatorio:
            def _abrir(_e=None, arq=arquivo_relatorio):
                self._abrir_arquivo_relatorio(arq)

            def _entrar(_e=None):
                for w in (frame, lbl_tit, lbl_val):
                    w.config(bg=bg_hover)

            def _sair(_e=None):
                for w in (frame, lbl_tit, lbl_val):
                    w.config(bg=bg_padrao)

            for w in (frame, lbl_tit, lbl_val):
                w.config(cursor="hand2")
                w.bind("<Button-1>", _abrir, add="+")
                w.bind("<Enter>", _entrar, add="+")
                w.bind("<Leave>", _sair, add="+")

        if dica:
            for w in (frame, lbl_tit, lbl_val):
                self._tip(w, dica)

        return lbl_val

    def _contar_linhas_relatorio(self, nome_arquivo: str) -> int:
        caminho = REPORTS_DIR / nome_arquivo
        if not caminho.exists():
            return 0
        try:
            with open(caminho, "r", encoding="utf-8-sig") as f:
                total = sum(1 for line in f if line.strip()) - 1
                return max(0, total)
        except Exception:
            return 0

    def _limpar_inconsistencias(self):
        confirmar = messagebox.askyesno(
            "Limpar Relatórios de Inconsistências",
            "Deseja realmente limpar os relatórios de inconsistências?\n\n"
            "• Serão ZERADOS:\n"
            "   - Duplicidades no ERP\n"
            "   - Notas Inexistentes\n"
            "   - Outros Erros\n"
            "   - Notas Sem Boletos\n"
            "   - Boletos Divergentes (> R$ 7)\n\n"
            "• Ficarão 100% PRESERVADOS:\n"
            "   - Todas as notas Lançadas com sucesso (notas_lancadas.csv)\n"
            "   - Todas as notas com status Pendente\n"
            "   - Notas de Produtos sem Cadastro e Controlados (baixadas após lançamento manual)\n\n"
            "Esta ação pode ser feita mesmo com a automação em andamento.\n\n"
            "Deseja prosseguir?"
        )
        if not confirmar:
            return

        arquivos_a_limpar = [
            "duplicidades.csv",
            "notas_inexistentes.csv",
            "outros_erros.csv",
            "notas_sem_boleto.csv",
            "boletos_divergentes.csv",
        ]

        for nome in arquivos_a_limpar:
            caminho = REPORTS_DIR / nome
            if caminho.exists():
                try:
                    caminho.unlink()
                except Exception as e:
                    print(f"[Painel] Aviso ao limpar {nome}: {e}")

        try:
            with get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "DELETE FROM notas WHERE status NOT IN ('pendente', 'aguardando_retry', 'verificar_duplicidade', 'produto_sem_cadastro', 'medicamento_controlado', 'lancado')"
                )
                conn.commit()
        except Exception as e:
            print(f"[Painel] Aviso ao limpar banco: {e}")

        self._atualizar_metricas()
        print("\n" + "=" * 65)
        print("[Painel] 🧹 Relatórios de inconsistências zerados com sucesso!")
        print("[Painel] ✅ Notas lançadas, pendentes, s/ Cadastro e Controlados foram preservadas.")
        print("=" * 65 + "\n")
        messagebox.showinfo(
            "Sucesso",
            "Relatórios de inconsistências foram limpos com sucesso!\n\n"
            "Notas Lançadas, Pendentes, s/ Cadastro e Controlados continuam intactas."
        )

    def _reprocessar_erros(self):
        qtd = reprocessar_erros()
        self._atualizar_metricas()
        if qtd > 0:
            print(f"[Painel] {qtd} nota(s) com erro foram recolocadas na fila para reprocessamento.")
            messagebox.showinfo(
                "Reprocessar Erros",
                f"{qtd} nota(s) com erro voltaram para a fila de pendentes!",
            )
        else:
            messagebox.showinfo(
                "Reprocessar Erros",
                "Não há notas com erro para reprocessar no momento.",
            )

    @staticmethod
    def _filtrar_notas_recentes(notas: list, max_horas: int = 48) -> list:
        """Mantém apenas notas criadas nas últimas max_horas (se max_horas <= 0, retorna todas)."""
        if max_horas is None or int(max_horas) <= 0:
            return list(notas)
        limite_dt = datetime.now() - timedelta(hours=int(max_horas))
        recentes = []
        for nota in notas:
            criado_raw = str(nota.get("criado_em") or "").strip()
            if not criado_raw:
                recentes.append(nota)
                continue
            try:
                if datetime.fromisoformat(criado_raw) >= limite_dt:
                    recentes.append(nota)
            except ValueError:
                recentes.append(nota)
        return recentes

    _filtrar_inexistentes_recentes = _filtrar_notas_recentes

    @staticmethod
    def _notificar_conciliacao_whatsapp(zap_inst, nota: dict, msg_citada: str, desc_direta: str) -> None:
        """Responde no WhatsApp quando uma nota pendente é confirmada como lançada (ou enfileira na outbox)."""
        if zap_inst is None:
            return
        num = nota["numero_nota"]
        origem = nota["origem_contato"]
        chat_reacao = nota.get("chat_origem") or origem
        remetente_info = f" (de {origem})" if origem and origem != chat_reacao else ""
        msg_direta = f"✅ A *NF {num}*{remetente_info}, {desc_direta}, já foi lançada no sistema!"
        enviou_resp = False
        try:
            enviou_resp = bool(
                zap_inst.responder_mensagem_nota(
                    num,
                    msg_citada,
                    origem_contato=chat_reacao,
                    mensagem_fallback=msg_direta,
                    max_rolagens=4,
                )
            )
        except Exception as err_resp:
            print(f"[WhatsApp] Aviso ao responder confirmação na NF {num}: {err_resp}")
        if not enviou_resp:
            enfileirar_pendencia_whatsapp(
                "resposta",
                chat_reacao,
                numero_nota=num,
                mensagem=msg_citada,
                mensagem_fallback=msg_direta,
            )

    def _conciliar_notas_sem_cadastro(self, erp_inst: ERPLancador, zap_inst=None) -> int:
        """
        Verifica no ERP se notas em 's/ Cadastro', 'Controlados' ou 'Inexistentes' (últimas 48h)
        já foram lançadas manualmente (Importadas) ou chegaram em 'Não Importadas' para lançamento.
        """
        pendencias_config = (
            (
                "produto_sem_cadastro",
                "produtos_sem_cadastro.csv",
                "s/ Cadastro",
                "Lançada manualmente após ajuste de cadastro",
                "✅ Essa nota já teve os itens cadastrados e foi lançada no sistema.",
                "que aguardava cadastro de itens",
            ),
            (
                "medicamento_controlado",
                "medicamentos_controlados.csv",
                "Controlados",
                "Controlado lançado manualmente no ERP",
                "✅ Essa nota (medicamento controlado) já foi lançada no sistema.",
                "que aguardava lançamento manual (controlado)",
            ),
        )

        resolvidas = 0
        for status_alvo, arquivo_csv, rotulo, desc_lancada, msg_citada, desc_direta in pendencias_config:
            notas_pendentes = obter_notas_por_status(status_alvo)
            if not notas_pendentes:
                continue

            print(f"[Painel] 🔍 Conferindo {len(notas_pendentes)} nota(s) em '{rotulo}' na aba Importadas do ERP...")
            for nota in notas_pendentes:
                if self.evento_parar.is_set():
                    return resolvidas
                num = nota["numero_nota"]
                origem = nota["origem_contato"]
                id_unico = nota["id_unico"]

                ja_importada = erp_inst.verificar_nota_ja_importada(num)
                if ja_importada is True:
                    atualizar_status_nota(id_unico, "lancado", None)
                    remover_nota_do_relatorio(arquivo_csv, num)
                    registrar_nota_lancada(num, origem, desc_lancada)
                    print(f"[Painel] ✅ NF {num} encontrada em Importadas! Removida de '{rotulo}' e marcada como Lançada.")
                    resolvidas += 1
                    self.after(0, self._atualizar_metricas)
                    self._notificar_conciliacao_whatsapp(zap_inst, nota, msg_citada, desc_direta)

        max_horas = max(0, int(getattr(self, "_limite_rechecagem_horas_cache", LIMITE_RECHECAGEM_HORAS)))
        desc_janela = f"últimas {max_horas}h" if max_horas > 0 else "sem limite"
        erros_reabertos_auto = getattr(self, "_erros_reabertos_auto", None)
        if erros_reabertos_auto is None:
            erros_reabertos_auto = set()
            self._erros_reabertos_auto = erros_reabertos_auto

        pendencias_rechecagem = (
            (
                "nota_inexistente",
                "notas_inexistentes.csv",
                "Inexistentes",
                "Nota antes inexistente encontrada em Importadas",
                "✅ Essa nota já chegou e foi lançada no sistema.",
                "que antes não constava no sistema",
                False,
            ),
            (
                "erro",
                "outros_erros.csv",
                "Outros Erros",
                "Nota com erro anterior encontrada em Importadas",
                "✅ Essa nota que havia dado erro já foi lançada no sistema.",
                "que havia dado erro no lançamento",
                True,
            ),
        )

        for status_rec, arq_rec, rotulo_rec, desc_imp, msg_cit_rec, desc_dir_rec, limitar_reabertura in pendencias_rechecagem:
            notas_rec = self._filtrar_notas_recentes(obter_notas_por_status(status_rec), max_horas=max_horas)
            if not notas_rec:
                continue
            print(f"[Painel] 🔍 Conferindo {len(notas_rec)} nota(s) em '{rotulo_rec}' ({desc_janela}) no ERP...")
            for nota in notas_rec:
                if self.evento_parar.is_set():
                    return resolvidas
                num = nota["numero_nota"]
                origem = nota["origem_contato"]
                id_unico = nota["id_unico"]

                status_erp = erp_inst.verificar_status_nota_no_erp(num, verificar_nao_importadas=True)
                if status_erp == "importada":
                    atualizar_status_nota(id_unico, "lancado", None)
                    remover_nota_do_relatorio(arq_rec, num)
                    registrar_nota_lancada(num, origem, desc_imp)
                    print(f"[Painel] ✅ NF {num} ({rotulo_rec}) já consta em Importadas! Marcada como Lançada.")
                    resolvidas += 1
                    self.after(0, self._atualizar_metricas)
                    self._notificar_conciliacao_whatsapp(zap_inst, nota, msg_cit_rec, desc_dir_rec)
                elif status_erp == "nao_importada":
                    if limitar_reabertura and id_unico in erros_reabertos_auto:
                        continue
                    reabrir_nota_por_numero(num)
                    remover_nota_do_relatorio(arq_rec, num)
                    if limitar_reabertura:
                        erros_reabertos_auto.add(id_unico)
                    print(f"[Painel] 📥 NF {num} ({rotulo_rec}) está em Não Importadas! Recolocada na fila para lançamento.")
                    resolvidas += 1
                    self.after(0, self._atualizar_metricas)

        return resolvidas

    def _conferir_sem_cadastro_manual(self):
        if self.esta_executando:
            return
        max_horas = max(0, int(getattr(self, "_limite_rechecagem_horas_cache", LIMITE_RECHECAGEM_HORAS)))
        total_aguardando = (
            len(obter_notas_por_status("produto_sem_cadastro"))
            + len(obter_notas_por_status("medicamento_controlado"))
            + len(self._filtrar_notas_recentes(obter_notas_por_status("nota_inexistente"), max_horas=max_horas))
            + len(self._filtrar_notas_recentes(obter_notas_por_status("erro"), max_horas=max_horas))
        )
        if total_aguardando == 0:
            messagebox.showinfo(
                "Conferir Pendentes Manuais",
                "Não há notas em 's/ Cadastro', 'Controlados', 'Inexistentes' ou 'Outros Erros' para conferir no momento.",
            )
            return

        self._salvar_configuracoes_interface()
        url = self.var_erp_url.get().strip()
        user = self.var_erp_usuario.get().strip()
        senha = self.var_erp_senha.get().strip()
        headless = not self.var_modo_teste.get()

        def tarefa_conferir():
            resolvidas = 0
            with ERPLancador(headless=headless, url=url, usuario=user, senha=senha) as erp_inst:
                if erp_inst.login_e_navegar_para_entrada():
                    resolvidas = self._conciliar_notas_sem_cadastro(erp_inst)
            restantes = (
                len(obter_notas_por_status("produto_sem_cadastro"))
                + len(obter_notas_por_status("medicamento_controlado"))
                + len(self._filtrar_notas_recentes(obter_notas_por_status("nota_inexistente"), max_horas=max_horas))
                + len(self._filtrar_notas_recentes(obter_notas_por_status("erro"), max_horas=max_horas))
            )
            self.after(
                0,
                lambda: messagebox.showinfo(
                    "Conferência Concluída",
                    f"Conferência finalizada!\n\n"
                    f"• Já lançadas e removidas das pendências: {resolvidas}\n"
                    f"• Ainda aguardando lançamento no ERP: {restantes}",
                ),
            )

        self._iniciar_tarefa(tarefa_conferir, f"Conferindo {total_aguardando} nota(s) pendente(s)...")

    def _zerar_checkpoint(self):
        confirmar = messagebox.askyesno(
            "Zerar Checkpoint",
            "Deseja realmente zerar o checkpoint do WhatsApp?\n\n"
            "Isso fará com que o robô redefina o marco zero no momento atual na próxima execução, "
            "ignorando todo o histórico anterior (ótimo para quando você levar o projeto para outra máquina)."
        )
        if confirmar:
            zerar_checkpoint_whatsapp()
            messagebox.showinfo(
                "Sucesso",
                "Checkpoint zerado com sucesso!\n"
                "Na próxima vez que o robô iniciar, ele considerará as mensagens a partir deste instante."
            )

    def _abrir_caminho_sistema(self, caminho: Path) -> None:
        caminho_str = str(caminho.resolve())
        if sys.platform == "darwin":
            subprocess.run(["open", caminho_str])
        elif sys.platform == "win32":
            os.startfile(caminho_str)
        else:
            subprocess.run(["xdg-open", caminho_str])

    def _abrir_pasta_relatorios(self):
        try:
            self._abrir_caminho_sistema(REPORTS_DIR)
        except Exception as e:
            messagebox.showerror("Erro", f"Não foi possível abrir a pasta: {e}")

    def _abrir_log_erros(self):
        try:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            hoje = datetime.now().strftime("%Y-%m-%d")
            arq_erros = LOGS_DIR / f"erros_{hoje}.log"
            arq_geral = LOGS_DIR / f"lancador_{hoje}.log"
            if arq_erros.exists():
                self._abrir_caminho_sistema(arq_erros)
            elif arq_geral.exists():
                messagebox.showinfo(
                    "Sem Erros Hoje",
                    f"Nenhum erro foi registrado hoje!\nAbrindo o log geral ({arq_geral.name}).",
                )
                self._abrir_caminho_sistema(arq_geral)
            else:
                self._abrir_caminho_sistema(LOGS_DIR)
        except Exception as e:
            messagebox.showerror("Erro", f"Não foi possível abrir o log de erros: {e}")

    def _remover_pendente_selecionada(self):
        """Remove manualmente uma nota selecionada da fila de pendentes."""
        sel = self.list_pendentes.curselection()
        if not sel:
            messagebox.showinfo("Seleção", "Selecione uma nota na 'Fila de Notas Pendentes' para remover.")
            return
        idx = int(sel[0])
        texto_item = self.list_pendentes.get(idx)
        id_unico = self._pendentes_ids_visiveis[idx] if 0 <= idx < len(self._pendentes_ids_visiveis) else ""
        if not messagebox.askyesno(
            "Remover da Fila",
            f"Deseja remover da fila local o item selecionado?\n\n{texto_item}",
        ):
            return
        removidos = excluir_nota_por_id(id_unico) if id_unico else 0
        if removidos > 0:
            print(f"[Painel] 🗑️ Item removido da fila local: {texto_item}")
            self._atualizar_metricas()

    @staticmethod
    def _ler_linhas_csv_relatorio(caminho: Path) -> tuple:
        """Lê cabeçalho e linhas de um CSV de relatório (utf-8-sig, ';' ou ',')."""
        with open(caminho, "r", newline="", encoding="utf-8-sig") as f:
            amostra = f.readline()
            f.seek(0)
            delim = ";" if ";" in amostra else ","
            linhas = [l for l in csv.reader(f, delimiter=delim) if any(c.strip() for c in l)]
        if not linhas:
            return [], []
        return linhas[0], linhas[1:]

    def _abrir_arquivo_relatorio(self, nome_arquivo):
        try:
            caminho = REPORTS_DIR / nome_arquivo
            if not caminho.exists():
                messagebox.showinfo("Relatório Vazio", f"Nenhuma ocorrência registrada em '{nome_arquivo}' até o momento.")
                return

            cabecalho, dados = self._ler_linhas_csv_relatorio(caminho)
            if not cabecalho:
                messagebox.showinfo("Relatório Vazio", f"Nenhuma ocorrência registrada em '{nome_arquivo}' até o momento.")
                return

            titulos = {
                "notas_lancadas.csv": "Notas Lançadas",
                "duplicidades.csv": "Duplicidades no ERP",
                "notas_inexistentes.csv": "Notas Inexistentes",
                "produtos_sem_cadastro.csv": "Produtos sem Cadastro",
                "medicamentos_controlados.csv": "Medicamentos Controlados",
                "outros_erros.csv": "Outros Erros",
                "notas_sem_boleto.csv": "Notas sem Boleto",
                "boletos_divergentes.csv": "Boletos Divergentes",
            }
            titulo_janela = titulos.get(nome_arquivo, nome_arquivo)

            dlg = tk.Toplevel(self)
            dlg.title(f"Relatório — {titulo_janela} ({nome_arquivo})")
            dlg.geometry("900x500")
            dlg.minsize(680, 380)
            dlg.transient(self)

            self.update_idletasks()
            x = self.winfo_rootx() + max(20, (self.winfo_width() - 900) // 2)
            y = self.winfo_rooty() + max(20, (self.winfo_height() - 500) // 2)
            dlg.geometry(f"+{x}+{y}")

            container = ttk.Frame(dlg, padding=10)
            container.pack(fill=tk.BOTH, expand=True)

            topo = ttk.Frame(container)
            topo.pack(fill=tk.X, pady=(0, 8))

            ttk.Label(topo, text="🔍 Buscar:").pack(side=tk.LEFT, padx=(0, 6))
            var_busca = tk.StringVar()
            ent_busca = ttk.Entry(topo, textvariable=var_busca, width=32, font=("Menlo", 9))
            ent_busca.pack(side=tk.LEFT, padx=(0, 10))
            self._tip(ent_busca, "Filtra linhas por número da nota, contato/origem ou detalhes.")

            lbl_contagem = ttk.Label(topo, text="")
            lbl_contagem.pack(side=tk.LEFT)

            ttk.Button(
                topo,
                text="📂 Abrir no Excel / CSV",
                command=lambda: self._abrir_caminho_sistema(caminho),
            ).pack(side=tk.RIGHT)

            status_por_arquivo = {
                "notas_lancadas.csv": "lancado",
                "duplicidades.csv": "duplicada_erp",
                "notas_inexistentes.csv": "nota_inexistente",
                "produtos_sem_cadastro.csv": "produto_sem_cadastro",
                "medicamentos_controlados.csv": "medicamento_controlado",
                "outros_erros.csv": "erro",
                "notas_sem_boleto.csv": None,
                "boletos_divergentes.csv": None,
            }
            status_db_alvo = status_por_arquivo.get(nome_arquivo)
            idx_col_num = next(
                (i for i, col in enumerate(cabecalho) if "numero" in col.lower() and "nota" in col.lower()),
                1 if len(cabecalho) > 1 else 0,
            )

            frame_tab = ttk.Frame(container)
            frame_tab.pack(fill=tk.BOTH, expand=True)

            col_ids = [f"col_{i}" for i in range(len(cabecalho))]
            tree = ttk.Treeview(frame_tab, columns=col_ids, show="headings", selectmode="browse")
            for idx, nome_col in enumerate(cabecalho):
                cid = col_ids[idx]
                tree.heading(cid, text=nome_col)
                nome_low = nome_col.lower()
                if "data" in nome_low or "hora" in nome_low:
                    largura = 145
                elif "nota" in nome_low:
                    largura = 110
                elif "origem" in nome_low or "contato" in nome_low:
                    largura = 175
                else:
                    largura = 360
                tree.column(cid, width=largura, minwidth=80)

            scroll_y = ttk.Scrollbar(frame_tab, orient=tk.VERTICAL, command=tree.yview)
            scroll_x = ttk.Scrollbar(frame_tab, orient=tk.HORIZONTAL, command=tree.xview)
            tree.configure(yscrollcommand=scroll_y.set, xscrollcommand=scroll_x.set)
            tree.grid(row=0, column=0, sticky="nsew")
            scroll_y.grid(row=0, column=1, sticky="ns")
            scroll_x.grid(row=1, column=0, sticky="ew")
            frame_tab.rowconfigure(0, weight=1)
            frame_tab.columnconfigure(0, weight=1)

            linhas_atuais = [list(reversed(dados))]

            def renderizar_linhas(*_args):
                termo = var_busca.get().strip().lower()
                tree.delete(*tree.get_children())
                exibidas = 0
                for idx, linha in enumerate(linhas_atuais[0]):
                    valores = [linha[i] if i < len(linha) else "" for i in range(len(cabecalho))]
                    if termo and not any(termo in str(v).lower() for v in valores):
                        continue
                    tree.insert("", tk.END, iid=str(idx), values=valores)
                    exibidas += 1
                total = len(linhas_atuais[0])
                lbl_contagem.config(text=f"Exibindo {exibidas} de {total} registro(s)")

            def recarregar_csv():
                if not caminho.exists():
                    linhas_atuais[0] = []
                else:
                    _, novos_dados = self._ler_linhas_csv_relatorio(caminho)
                    linhas_atuais[0] = list(reversed(novos_dados))
                renderizar_linhas()

            def mostrar_detalhes(_event=None):
                sel = tree.selection()
                if not sel:
                    return
                vals = tree.item(sel[0], "values")
                detalhes = "\n".join(f"• {cabecalho[i]}: {vals[i]}" for i in range(min(len(cabecalho), len(vals))))
                messagebox.showinfo(f"Detalhes — {titulo_janela}", detalhes, parent=dlg)

            def excluir_selecionada(_event=None):
                sel = tree.selection()
                if not sel:
                    messagebox.showinfo("Seleção", "Selecione uma linha do relatório para excluir.", parent=dlg)
                    return
                vals = tree.item(sel[0], "values")
                num_nf = str(vals[idx_col_num]).strip() if idx_col_num < len(vals) else ""
                if not num_nf:
                    return
                msg_extra = (
                    "\n(Apenas o registro financeiro será removido do CSV; o status de lançada permanece no banco.)"
                    if status_db_alvo is None
                    else "\n(Será removida deste relatório e do banco local para não ser reprocessada.)"
                )
                if not messagebox.askyesno(
                    "Excluir Nota do Relatório",
                    f"Deseja excluir a NF {num_nf} de '{titulo_janela}'?{msg_extra}",
                    parent=dlg,
                ):
                    return
                remover_nota_do_relatorio(nome_arquivo, num_nf)
                if status_db_alvo is not None:
                    excluir_nota_por_numero(num_nf, status_alvo=status_db_alvo)
                print(f"[Painel] 🗑️ NF {num_nf} excluída manualmente de '{nome_arquivo}'.")
                recarregar_csv()
                self._atualizar_metricas()

            ttk.Button(topo, text="🔄 Atualizar", command=recarregar_csv).pack(side=tk.RIGHT, padx=(0, 6))
            ttk.Button(topo, text="🗑️ Excluir Selecionada", command=excluir_selecionada).pack(side=tk.RIGHT, padx=(0, 6))
            tree.bind("<Double-1>", mostrar_detalhes)
            tree.bind("<Delete>", excluir_selecionada)
            var_busca.trace_add("write", renderizar_linhas)

            renderizar_linhas()
            ent_busca.focus_set()
        except Exception as e:
            messagebox.showerror("Erro", f"Não foi possível abrir o relatório: {e}")

    def _atualizar_status_zap_ui(self, status_zap: str) -> None:
        """Atualiza o selo visual de conexão do WhatsApp na barra superior."""
        if not hasattr(self, "lbl_status_zap"):
            return
        if status_zap == "conectado":
            self.lbl_status_zap.config(
                text="🟢 WhatsApp: Conectado",
                fg="#155724",
                bg="#d4edda",
                relief=tk.GROOVE,
                bd=1,
            )
        elif status_zap == "sem_conexao":
            self.lbl_status_zap.config(
                text="⚠️ WhatsApp sem conexão — tentando reconectar",
                fg="#856404",
                bg="#fff3cd",
                relief=tk.GROOVE,
                bd=1,
            )
        elif status_zap == "qr_code":
            self.lbl_status_zap.config(
                text="🔴 WhatsApp DESCONECTADO — QR Code necessário!",
                fg="#ffffff",
                bg="#dc3545",
                relief=tk.SOLID,
                bd=1,
            )
        else:
            self.lbl_status_zap.config(text="", bg=self.cget("bg"), relief=tk.FLAT, bd=0)

    def _definir_estado(self, rodando: bool, mensagem: str = None):
        self.esta_executando = rodando
        if rodando:
            self.lbl_status_circulo.config(text="●", fg="#28a745")
            self.lbl_status_texto.config(text=mensagem or "Executando...")
            self.btn_iniciar.config(state=tk.DISABLED)
            self.btn_parar.config(state=tk.NORMAL)
            self.btn_ciclo_unico.config(state=tk.DISABLED)
            self.btn_apenas_zap.config(state=tk.DISABLED)
            if hasattr(self, "btn_abrir_zap"):
                self.btn_abrir_zap.config(state=tk.DISABLED)
            self.btn_apenas_erp.config(state=tk.DISABLED)
            self.btn_testar_nota.config(state=tk.DISABLED)
            if hasattr(self, "btn_conferir_sem_cad"):
                self.btn_conferir_sem_cad.config(state=tk.DISABLED)
        else:
            self.lbl_status_circulo.config(text="●", fg="#dc3545")
            self.lbl_status_texto.config(text=mensagem or "Automação Parada")
            self._atualizar_status_zap_ui("")
            self.btn_iniciar.config(state=tk.NORMAL)
            self.btn_parar.config(state=tk.DISABLED)
            self.btn_ciclo_unico.config(state=tk.NORMAL)
            self.btn_apenas_zap.config(state=tk.NORMAL)
            if hasattr(self, "btn_abrir_zap"):
                self.btn_abrir_zap.config(state=tk.NORMAL)
            self.btn_apenas_erp.config(state=tk.NORMAL)
            self.btn_testar_nota.config(state=tk.NORMAL)
            if hasattr(self, "btn_conferir_sem_cad"):
                self.btn_conferir_sem_cad.config(state=tk.NORMAL)

    def _iniciar_tarefa(self, funcao_alvo, mensagem_status):
        if self.esta_executando:
            return
        self.evento_parar.clear()
        self._definir_estado(True, mensagem_status)

        def worker():
            try:
                funcao_alvo()
            except Exception as e:
                print(f"[Painel - Erro] {e}")
                registrar_excecao_log(f"Painel worker ({mensagem_status})", e, log_dir=LOGS_DIR)
            finally:
                self.after(0, lambda: self._definir_estado(False))
                self.after(0, self._atualizar_metricas)

        self.thread_execucao = threading.Thread(target=worker, daemon=True)
        self.thread_execucao.start()

    def _reabrir_nota_manual(self):
        numero = self.var_nota_teste.get().strip()
        if not numero:
            messagebox.showwarning("Atenção", "Digite o número da nota que deseja reabrir na fila!")
            return
        qtd = reabrir_nota_por_numero(numero)
        self._atualizar_metricas()
        print(f"[Painel] NF {numero} recolocada na fila ({qtd} registro(s)).")
        messagebox.showinfo(
            "Reabrir Nota",
            f"A NF {numero} foi colocada como pendente na fila ({qtd} registro(s))!\n"
            "Ela será processada automaticamente no próximo ciclo.",
        )

    def _executar_teste_nota_manual(self):
        numero = self.var_nota_teste.get().strip()
        if not numero:
            messagebox.showwarning("Atenção", "Digite o número da nota que deseja testar!")
            return

        self._salvar_configuracoes_interface()
        url = self.var_erp_url.get().strip()
        user = self.var_erp_usuario.get().strip()
        senha = self.var_erp_senha.get().strip()
        headless = not self.var_modo_teste.get()

        def teste():
            print("\n" + "=" * 65)
            print(f"[Teste Manual] Testando lançamento da nota: {numero}")
            print(f"[Teste Manual] Central: {url} | Usuário: {user}")
            print("=" * 65)

            origem = "Teste_Manual"
            inserir_nota(numero_nota=numero, origem_contato=origem)
            id_unico = gerar_id_unico(origem, numero)

            with ERPLancador(headless=headless, url=url, usuario=user, senha=senha) as erp:
                erp.login_e_navegar_para_entrada()
                resultado = erp.lancar_nota(id_unico=id_unico, numero_nota=numero, origem_contato=origem)
                status = resultado.get("status", "")
                msg = resultado.get("mensagem", "")

                print("=" * 65)
                print(f"[Teste Manual] Concluído! Status: {status.upper()} - {msg}")
                print("=" * 65)

        self._iniciar_tarefa(teste, f"Testando Lançamento da Nota {numero}...")

    def _atualizar_cache_int(self, attr: str, var: tk.IntVar, minimo: int = 0) -> None:
        """Mantém cache thread-safe para Spinboxes lidos durante o loop contínuo."""
        try:
            setattr(self, attr, max(minimo, int(var.get())))
        except (tk.TclError, ValueError, TypeError):
            pass

    def _obter_int_seguro(self, var: tk.IntVar, padrao: int, minimo: int = 1) -> int:
        try:
            val = int(var.get())
            return max(minimo, val)
        except Exception:
            return padrao

    def _iniciar_continuo(self):
        self._salvar_configuracoes_interface()
        url = self.var_erp_url.get().strip()
        user = self.var_erp_usuario.get().strip()
        senha = self.var_erp_senha.get().strip()
        limite_inicial = self._obter_int_seguro(self.var_limite_notas, LIMITE_NOTAS_POR_EXECUCAO)
        intervalo_inicial = self._obter_int_seguro(self.var_intervalo, INTERVALO_MONITORAMENTO_SEGUNDOS)
        regras_alerta_inicial = self._obter_regras_alerta_atual()
        headless = not self.var_modo_teste.get()

        def loop_continuo():
            limite = limite_inicial
            intervalo = intervalo_inicial
            regras_alerta = regras_alerta_inicial
            min_conc = self._intervalo_conciliacao_cache
            min_rel = self._intervalo_relatorio_cache
            desc_conc = f"{min_conc} min" if min_conc > 0 else "Desativado"
            desc_rel = f"{min_rel} min" if min_rel > 0 else "Desativado"
            print(f"[Painel] Iniciando monitoramento contínuo em tempo real...")
            print(f"[Painel] Central ERP: {url} | Intervalo: {intervalo}s | Navegador: {'Oculto' if headless else 'Visível'}")
            print(f"[Painel] Temporizadores: Conferência = {desc_conc} | Relatório WhatsApp = {desc_rel}")
            if any(r.get("ativo", True) for r in regras_alerta):
                print(f"[Painel] Notificações ativas no WhatsApp: {formatar_resumo_regras_alertas(regras_alerta)}")

            backup_inicial_feito = False
            ultimo_backup = time.time()
            ultima_checagem_sem_cad = time.time()
            ultimo_relatorio_horario = time.time()
            erp_indisponivel_desde = None
            evento_fim_loop = threading.Event()

            self.evento_reciclar_forcado.clear()
            self.heartbeat.ativar()
            self.heartbeat.pulsar("inicio_monitoramento")
            threading.Thread(
                target=self._supervisionar_heartbeat,
                args=(evento_fim_loop,),
                daemon=True,
            ).start()

            try:
                while not self.evento_parar.is_set():
                    reciclagem_solicitada = False
                    try:
                        inicio_sessao_navegadores = time.time()
                        self.heartbeat.pulsar("abrindo_navegadores")
                        with sync_playwright() as p:
                            # 1. Abre o WhatsApp uma única vez e mantém ativo na tela
                            with WhatsAppMonitor(
                                headless=headless,
                                playwright_instance=p,
                                chats_ignorar=self._ignorar_cache,
                                chat_alvo=self._chat_alvo_cache,
                                avisos_grupo=self._obter_config_avisos_atual()[0],
                            ) as zap:
                                if not zap.abrir_e_garantir_login():
                                    self.after(0, lambda s=zap.status_conexao: self._atualizar_status_zap_ui(s))
                                    if zap.status_conexao == "qr_code":
                                        self._enviar_email_emergencia(
                                            "⚠️ Lançador de Notas: WhatsApp Desconectado (QR Code)",
                                            "O WhatsApp Web precisa de nova leitura do QR Code para continuar capturando notas e enviando alertas.",
                                            chave_cooldown="zap_qr_code",
                                        )
                                    print("[Painel - Watchdog] WhatsApp não autenticou; nova tentativa em 15s...")
                                    for _ in range(15):
                                        if self.evento_parar.is_set():
                                            break
                                        time.sleep(1)
                                    continue

                                self.after(0, lambda: self._atualizar_status_zap_ui("conectado"))
                                print("[Painel] WhatsApp Web conectado e pronto na tela.")

                                # 2. Abre o ERP uma única vez, faz login e posiciona no Rec_1020
                                with ERPLancador(headless=headless, url=url, usuario=user, senha=senha, playwright_instance=p) as erp:
                                    if erp.login_e_navegar_para_entrada():
                                        print("[Painel] ERP conectado e posicionado na tela Rec_1020.")
                                        erp_indisponivel_desde = None
                                    else:
                                        print("[Painel - Aviso] ERP indisponível no início; o robô tentará reconectar nos próximos ciclos.")
                                        if erp_indisponivel_desde is None:
                                            erp_indisponivel_desde = time.time()
                                    print("[Painel] 🚀 Automação pronta! WhatsApp e ERP sincronizados sem recarregar.")

                                    if not backup_inicial_feito:
                                        executar_backup()
                                        ultimo_backup = time.time()
                                        backup_inicial_feito = True

                                    while not self.evento_parar.is_set():
                                        try:
                                            self.heartbeat.pulsar("inicio_ciclo")

                                            # Atualiza filtros e parâmetros em tempo real de forma thread-safe
                                            zap.chats_ignorar = self._ignorar_cache
                                            zap.chat_alvo = self._chat_alvo_cache
                                            zap.avisos_grupo = self._obter_config_avisos_atual()[0]
                                            regras_alerta = self._obter_regras_alerta_atual()
                                            limite = max(1, int(self._limite_cache))
                                            intervalo = max(1, int(self._intervalo_cache))

                                            # Auto-recuperação do ERP caso a sessão tenha expirado ou a rede tenha voltado
                                            erp_pronto = erp.verificar_ou_recuperar_sessao()
                                            if erp_pronto:
                                                erp_indisponivel_desde = None
                                            else:
                                                if erp_indisponivel_desde is None:
                                                    erp_indisponivel_desde = time.time()
                                                elif time.time() - erp_indisponivel_desde >= 900:
                                                    self._enviar_email_emergencia(
                                                        "🚨 Lançador de Notas: ERP Offline há mais de 15 min",
                                                        f"O sistema não conseguiu reconectar ou autenticar no ERP ({url}) nos últimos 15 minutos.",
                                                        chave_cooldown="erp_fora_do_ar",
                                                    )

                                            # Varre novas mensagens no WhatsApp aberto
                                            self.heartbeat.pulsar("varredura_whatsapp")
                                            zap.ler_mensagens_e_enfileirar()
                                            self.after(0, lambda s=zap.status_conexao: self._atualizar_status_zap_ui(s))
                                            self.after(0, self._atualizar_metricas)

                                            if zap.status_conexao == "qr_code":
                                                self._enviar_email_emergencia(
                                                    "⚠️ Lançador de Notas: WhatsApp Desconectado (QR Code)",
                                                    "O WhatsApp Web desconectou durante a operação e aguarda nova leitura do QR Code.",
                                                    chave_cooldown="zap_qr_code",
                                                )

                                            # Drena fila de reenvio de reações/respostas/alertas pendentes
                                            if zap.status_conexao == "conectado":
                                                self._processar_outbox_whatsapp(zap)

                                            # Processa notas pendentes diretamente no ERP já aberto
                                            if erp_pronto:
                                                notas_pendentes = obter_notas_pendentes(limite=limite)
                                                for nota in notas_pendentes:
                                                    if self.evento_parar.is_set() or self.evento_reciclar_forcado.is_set():
                                                        break

                                                    num = nota["numero_nota"]
                                                    origem = nota["origem_contato"]
                                                    id_unico = nota["id_unico"]

                                                    self.heartbeat.pulsar("processando_nf", f"NF {num}")
                                                    res = erp.lancar_nota(id_unico=id_unico, numero_nota=num, origem_contato=origem)
                                                    st = res.get("status", "")
                                                    self.after(0, self._atualizar_metricas)

                                                    if st == "adiado":
                                                        print("[Painel] ERP indisponível no momento; interrompendo lote neste ciclo.")
                                                        break

                                                    # Se lançada com sucesso, reage com 👍 no WhatsApp já aberto
                                                    chat_reacao = nota.get("chat_origem") or origem
                                                    if st == "lancado":
                                                        reagiu = False
                                                        try:
                                                            reagiu = bool(zap.reagir_mensagem_nota_lancada(num, origem_contato=chat_reacao))
                                                        except Exception as err_reagir:
                                                            print(f"[WhatsApp] Aviso ao reagir com 👍: {err_reagir}")
                                                        if not reagiu:
                                                            enfileirar_pendencia_whatsapp("reacao", chat_reacao, numero_nota=num)
                                                    else:
                                                        msg_grupo = obter_mensagem_resposta_grupo(st)
                                                        if msg_grupo:
                                                            respondeu = False
                                                            try:
                                                                respondeu = bool(zap.responder_mensagem_nota(num, msg_grupo, origem_contato=chat_reacao))
                                                            except Exception as err_resp:
                                                                print(f"[WhatsApp] Aviso ao responder NF {num} no chat: {err_resp}")
                                                            if not respondeu:
                                                                enfileirar_pendencia_whatsapp(
                                                                    "resposta",
                                                                    chat_reacao,
                                                                    numero_nota=num,
                                                                    mensagem=msg_grupo,
                                                                )

                                                    # Dispara alerta de inconsistência/boleto se configurado
                                                    self._enviar_alertas_whatsapp(zap, regras_alerta, res, num, origem)

                                            # Conferência automática e relatório periódico configuráveis (em minutos; 0 = desativado)
                                            agora_ts = time.time()
                                            conc_min = max(0, int(self._intervalo_conciliacao_cache))
                                            rel_min = max(0, int(self._intervalo_relatorio_cache))
                                            eh_hora_relatorio = (rel_min > 0) and (agora_ts - ultimo_relatorio_horario >= rel_min * 60)
                                            eh_hora_conciliacao = (conc_min > 0) and (agora_ts - ultima_checagem_sem_cad >= conc_min * 60)

                                            if erp_pronto and (eh_hora_conciliacao or (eh_hora_relatorio and conc_min > 0)):
                                                self.heartbeat.pulsar("conciliacao")
                                                self._conciliar_notas_sem_cadastro(erp, zap_inst=zap)
                                                ultima_checagem_sem_cad = time.time()

                                            if eh_hora_relatorio:
                                                self.heartbeat.pulsar("relatorio_horario")
                                                self._enviar_relatorio_horario_whatsapp(zap, regras_alerta)
                                                ultimo_relatorio_horario = time.time()

                                            if zap.status_conexao == "conectado":
                                                self._processar_avisos_programados_grupo(zap)

                                            # Backup automático e compactação WAL periódicos a cada 6 horas
                                            if time.time() - ultimo_backup >= 21600:
                                                compactar_wal()
                                                executar_backup()
                                                ultimo_backup = time.time()

                                            # Reciclagem preventiva (6h) ou forçada pelo supervisor de travamento
                                            reciclar_agora = (
                                                self.evento_reciclar_forcado.is_set()
                                                or (time.time() - inicio_sessao_navegadores >= 21600)
                                            )
                                            if not self.evento_parar.is_set() and reciclar_agora:
                                                if self.evento_reciclar_forcado.is_set():
                                                    print("[Painel - Watchdog] ♻️ Executando reciclagem forçada dos navegadores após alerta de travamento...")
                                                    self.evento_reciclar_forcado.clear()
                                                else:
                                                    print("[Painel - Manutenção] ♻️ Reciclagem preventiva dos navegadores (6h) para liberar memória RAM...")
                                                compactar_wal()
                                                gc.collect()
                                                reciclagem_solicitada = True
                                                break

                                        except Exception as err_ciclo:
                                            registrar_excecao_log("Loop contínuo (ciclo)", err_ciclo, log_dir=LOGS_DIR)
                                            msg_err_low = str(err_ciclo).lower()
                                            if any(
                                                k in msg_err_low
                                                for k in (
                                                    "browser has been closed",
                                                    "connection closed while reading from the driver",
                                                    "pipe closed",
                                                    "epipe",
                                                )
                                            ):
                                                print(f"[Painel - Watchdog] Navegador/driver caiu ({err_ciclo}). Reiniciando navegadores em 15s...")
                                                break
                                            print(f"[Painel - Aviso] Falha temporária no ciclo (rede/ERP): {err_ciclo}. Tentando novamente em {intervalo}s...")

                                        self.heartbeat.pulsar("aguardando_proximo_ciclo")
                                        for _ in range(intervalo):
                                            if self.evento_parar.is_set() or self.evento_reciclar_forcado.is_set():
                                                break
                                            time.sleep(1)

                        # Limpeza segura de caches do Chromium APÓS fechar as duas instâncias de navegador
                        if reciclagem_solicitada:
                            bytes_cache = limpar_cache_chromium_seguro([WHATSAPP_SESSION_DIR, ERP_SESSION_DIR])
                            if bytes_cache > 0:
                                mb_cache = bytes_cache / (1024 * 1024)
                                print(f"[Painel - Manutenção] 🧹 Cache do Chromium limpo com segurança ({mb_cache:.1f} MB liberados).")

                    except Exception as err_watchdog:
                        if self.evento_parar.is_set():
                            break
                        registrar_excecao_log("Loop contínuo (Watchdog)", err_watchdog, log_dir=LOGS_DIR)
                        print(f"[Painel - Watchdog] Falha crítica na sessão do navegador: {err_watchdog}. Reiniciando em 15s...")

                    if not self.evento_parar.is_set():
                        espera_reinicio = 3 if reciclagem_solicitada else 15
                        for _ in range(espera_reinicio):
                            if self.evento_parar.is_set():
                                break
                            time.sleep(1)
            finally:
                evento_fim_loop.set()
                self.heartbeat.desativar()
                compactar_wal()
                executar_backup()

            print("[Painel] Monitoramento contínuo finalizado.")

        self._iniciar_tarefa(loop_continuo, "Monitoramento Contínuo Ativo")

    def _executar_ciclo_unico(self):
        self._salvar_configuracoes_interface()
        url = self.var_erp_url.get().strip()
        user = self.var_erp_usuario.get().strip()
        senha = self.var_erp_senha.get().strip()
        limite = self._obter_int_seguro(self.var_limite_notas, LIMITE_NOTAS_POR_EXECUCAO)
        regras_alerta = self._obter_regras_alerta_atual()
        headless = not self.var_modo_teste.get()
        ignorar = self._ignorar_cache
        chat_alvo = self._chat_alvo_cache

        def ciclo():
            print(f"[Painel] Executando ciclo único na Central: {url}...")
            with sync_playwright() as p:
                with WhatsAppMonitor(
                    headless=headless,
                    playwright_instance=p,
                    chats_ignorar=ignorar,
                    chat_alvo=chat_alvo,
                ) as zap:
                    if not zap.abrir_e_garantir_login():
                        return
                    zap.ler_mensagens_e_enfileirar()
                    self.after(0, self._atualizar_metricas)

                    with ERPLancador(headless=headless, url=url, usuario=user, senha=senha, playwright_instance=p) as erp:
                        erp.login_e_navegar_para_entrada()
                        notas_pendentes = obter_notas_pendentes(limite=limite)
                        for nota in notas_pendentes:
                            res = erp.lancar_nota(nota["id_unico"], nota["numero_nota"], nota["origem_contato"])
                            st = res.get("status", "")
                            self.after(0, self._atualizar_metricas)
                            if st == "adiado":
                                print("[Painel] ERP indisponível no momento; interrompendo lote neste ciclo.")
                                break
                            chat_reacao = nota.get("chat_origem") or nota["origem_contato"]
                            if st == "lancado":
                                try:
                                    zap.reagir_mensagem_nota_lancada(nota["numero_nota"], origem_contato=chat_reacao)
                                except Exception as e:
                                    print(f"[WhatsApp] Aviso ao reagir com 👍: {e}")
                            else:
                                msg_grupo = obter_mensagem_resposta_grupo(st)
                                if msg_grupo:
                                    try:
                                        zap.responder_mensagem_nota(nota["numero_nota"], msg_grupo, origem_contato=chat_reacao)
                                    except Exception as e:
                                        print(f"[WhatsApp] Aviso ao responder NF {nota['numero_nota']} no chat: {e}")
                            self._enviar_alertas_whatsapp(zap, regras_alerta, res, nota["numero_nota"], nota["origem_contato"])
            print("[Painel] Ciclo concluído com sucesso.")

        self._iniciar_tarefa(ciclo, "Executando Ciclo Único...")

    def _executar_apenas_zap(self):
        self._salvar_configuracoes_interface()
        ignorar = self._ignorar_cache
        chat_alvo = self._chat_alvo_cache
        headless = not self.var_modo_teste.get()

        def zap():
            print("[Painel] Verificando novas mensagens no WhatsApp Web...")
            etapa_capturar_whatsapp(chats_ignorar=ignorar, headless=headless, chat_alvo=chat_alvo)
            print("[Painel] Verificação do WhatsApp concluída.")

        self._iniciar_tarefa(zap, "Lendo WhatsApp...")

    def _abrir_sessao_whatsapp(self):
        """Abre a sessão salva do WhatsApp Web em modo visível sem ler nem enfileirar notas."""
        def abrir_zap():
            print("[Painel] Abrindo sessão do WhatsApp Web (somente visualização/QR Code)...")
            with WhatsAppMonitor(headless=False) as zap:
                conectado = zap.abrir_e_garantir_login()
                self.after(0, lambda s=zap.status_conexao: self._atualizar_status_zap_ui(s))
                if conectado:
                    print("[Painel] 📱 WhatsApp Web aberto. Feche a janela do navegador ou clique em 'Parar' quando terminar.")
                else:
                    print("[Painel] 📱 Janela do WhatsApp aberta (aguardando login/QR Code). Feche a janela ou clique em 'Parar' para sair.")

                while not self.evento_parar.is_set():
                    try:
                        if not zap.page or zap.page.is_closed():
                            break
                        zap.page.wait_for_timeout(500)
                    except Exception:
                        break
            print("[Painel] Sessão do WhatsApp Web encerrada.")

        self._iniciar_tarefa(abrir_zap, "Sessão WhatsApp Aberta")

    def _executar_apenas_erp(self):
        self._salvar_configuracoes_interface()
        url = self.var_erp_url.get().strip()
        user = self.var_erp_usuario.get().strip()
        senha = self.var_erp_senha.get().strip()
        limite = self._obter_int_seguro(self.var_limite_notas, LIMITE_NOTAS_POR_EXECUCAO)
        headless = not self.var_modo_teste.get()

        def erp():
            print(f"[Painel] Lançando notas pendentes no ERP ({url})...")
            with ERPLancador(headless=headless, url=url, usuario=user, senha=senha) as erp_inst:
                erp_inst.login_e_navegar_para_entrada()
                notas_pendentes = obter_notas_pendentes(limite=limite)
                if not notas_pendentes:
                    print("[ERP] Nenhuma nota pendente de lançamento na fila.")
                for nota in notas_pendentes:
                    erp_inst.lancar_nota(nota["id_unico"], nota["numero_nota"], nota["origem_contato"])
                    self.after(0, self._atualizar_metricas)
            print("[Painel] Lançamento concluído.")

        self._iniciar_tarefa(erp, "Lançando no ERP...")

    def _parar(self):
        print("[Painel] Solicitando parada da automação... Aguarde o ciclo atual finalizar.")
        self.evento_parar.set()
        self.btn_parar.config(state=tk.DISABLED)

    def _supervisionar_heartbeat(self, evento_fim_loop: threading.Event) -> None:
        """Supervisor em background que detecta travamentos silenciosos via HeartbeatMonitor."""
        while not self.evento_parar.is_set() and not evento_fim_loop.is_set():
            for _ in range(30):
                if self.evento_parar.is_set() or evento_fim_loop.is_set():
                    return
                time.sleep(1)

            if self.heartbeat.esta_travado():
                atraso = int(self.heartbeat.segundos_sem_pulso() or 0)
                print(
                    f"[Painel - Watchdog Heartbeat] 🚨 Robô sem pulso há {atraso}s! "
                    "Solicitando reciclagem forçada dos navegadores..."
                )
                registrar_excecao_log(
                    "Heartbeat Watchdog",
                    RuntimeError(f"Sem pulso de atividade há {atraso}s."),
                    log_dir=LOGS_DIR,
                )
                self._enviar_email_emergencia(
                    "🚨 Lançador de Notas: Travamento Detectado (Reinício Automático)",
                    f"O monitoramento contínuo ficou sem resposta por {atraso} segundos.\n"
                    "O supervisor solicitou a reciclagem automática dos navegadores.",
                    chave_cooldown="heartbeat_travado",
                )
                self.evento_reciclar_forcado.set()
                self.heartbeat.pulsar("recuperacao_travamento", f"{atraso}s")

    def _despachar_alerta_ou_enfileirar(self, zap, destino: str, mensagem: str) -> bool:
        """Envia alerta no WhatsApp e enfileira na whatsapp_outbox caso falhe."""
        if not destino or not mensagem:
            return False
        try:
            enviado = bool(zap.enviar_alerta(destino, mensagem))
            if enviado:
                return True
        except Exception as err_alerta:
            print(f"[WhatsApp] Aviso ao enviar alerta: {err_alerta}")

        enfileirar_pendencia_whatsapp("alerta", destino, mensagem=mensagem)
        return False

    def _processar_outbox_whatsapp(self, zap) -> None:
        """Reenvia até 5 notificações/reações pendentes da fila whatsapp_outbox."""
        pendencias = obter_pendencias_whatsapp(limite=5, max_tentativas=5, max_idade_horas=24)
        for item in pendencias:
            if self.evento_parar.is_set() or self.evento_reciclar_forcado.is_set():
                break
            item_id = int(item["id"])
            tipo = item.get("tipo", "")
            destino = item.get("destino", "")
            numero_nota = item.get("numero_nota", "")
            mensagem = item.get("mensagem", "")
            fallback = item.get("mensagem_fallback", "")

            enviado = False
            try:
                if tipo == "reacao" and numero_nota:
                    enviado = bool(
                        zap.reagir_mensagem_nota_lancada(numero_nota, origem_contato=destino)
                    )
                elif tipo == "resposta" and numero_nota and mensagem:
                    enviado = bool(
                        zap.responder_mensagem_nota(
                            numero_nota,
                            mensagem,
                            origem_contato=destino,
                            mensagem_fallback=fallback or None,
                            max_rolagens=4,
                        )
                    )
                elif tipo == "alerta" and destino and mensagem:
                    enviado = bool(zap.enviar_alerta(destino, mensagem))
            except Exception as err_outbox:
                print(f"[WhatsApp - Outbox] Falha ao reenviar pendência #{item_id} ({tipo}): {err_outbox}")

            if enviado:
                remover_pendencia_whatsapp(item_id)
                print(f"[WhatsApp - Outbox] ✅ Pendência #{item_id} ({tipo}) reenviada com sucesso.")
            else:
                registrar_tentativa_pendencia_whatsapp(item_id)

    def _normalizar_regras_para_envio(self, regras_ou_destino=None) -> list:
        """Aceita lista de regras, string legada ou None (usa regras atuais)."""
        if regras_ou_destino is None:
            return self._obter_regras_alerta_atual()
        if isinstance(regras_ou_destino, str):
            return parsear_regras_alertas("", regras_ou_destino)
        if isinstance(regras_ou_destino, list):
            return regras_ou_destino
        return []

    def _enviar_alertas_whatsapp(self, zap, regras_ou_destino, res: dict, num: str, origem: str) -> None:
        """Envia alertas no WhatsApp para os destinatários inscritos em cada tipo de ocorrência."""
        regras = self._normalizar_regras_para_envio(regras_ou_destino)
        if not regras:
            return

        st = res.get("status", "")
        mensagens_por_tipo = {
            "produto_sem_cadastro": f"⚠️ *Alerta Lançador de Notas*\nA *NF {num}* possui produtos pendentes de cadastro no ERP!\nOrigem: {origem}",
            "medicamento_controlado": f"💊 *Alerta Medicamento Controlado*\nA *NF {num}* contém medicamento controlado/MS pendente e foi abortada para lançamento manual!\nOrigem: {origem}",
            "nota_inexistente": f"🔎 *Alerta Nota Inexistente*\nA *NF {num}* não existe no ERP (não apareceu no filtro ao digitar)!\nOrigem: {origem}",
        }
        if st == "erro":
            detalhe = " ".join(str(res.get("mensagem", "Erro inesperado")).split())[:180]
            mensagens_por_tipo["erro"] = (
                f"❌ *Alerta de Erro no Lançamento*\nA *NF {num}* caiu em Outros Erros!\nMotivo: {detalhe}\nOrigem: {origem}"
            )

        if st in mensagens_por_tipo:
            msg_st = mensagens_por_tipo[st]
            for destino in obter_destinos_por_tipo_alerta(regras, st):
                self._despachar_alerta_ou_enfileirar(zap, destino, msg_st)

        fin = res.get("financeiro", {})
        if fin.get("divergencia"):
            dif = fin.get("diferenca", 0.0)
            msg_div = f"💰 *Alerta Boleto Divergente*\nA *NF {num}* tem boleto R$ {dif:.2f} maior que a nota!\nOrigem: {origem}"
            for destino in obter_destinos_por_tipo_alerta(regras, "boleto_divergente"):
                self._despachar_alerta_ou_enfileirar(zap, destino, msg_div)

    def _montar_mensagem_relatorio_horario(self) -> Optional[str]:
        """Monta o resumo horário de pendências (s/ Cadastro, Erros, Duplicadas, s/ Boleto e Divergentes)."""
        def _fmt_lista(valores, limite=15):
            itens = [str(v) for v in valores if str(v).strip()]
            if not itens:
                return ""
            exibidos = ", ".join(itens[:limite])
            if len(itens) > limite:
                exibidos += f" (+{len(itens) - limite})"
            return exibidos

        sem_cad = list(dict.fromkeys(n["numero_nota"] for n in obter_notas_por_status("produto_sem_cadastro")))
        controlados = list(dict.fromkeys(n["numero_nota"] for n in obter_notas_por_status("medicamento_controlado")))
        erros = list(dict.fromkeys(n["numero_nota"] for n in obter_notas_por_status("erro")))
        inexistentes = list(dict.fromkeys(n["numero_nota"] for n in obter_notas_por_status("nota_inexistente")))
        duplicadas = [d["numero"] for d in listar_resumo_relatorio("duplicidades.csv")]
        sem_boleto = [d["numero"] for d in listar_resumo_relatorio("notas_sem_boleto.csv")]
        boletos_div_raw = listar_resumo_relatorio("boletos_divergentes.csv")
        boletos_div = [
            f"{d['numero']} (+R$ {d['extra']})" if d.get("extra") else d["numero"]
            for d in boletos_div_raw
        ]

        secoes = []
        if sem_cad:
            secoes.append(f"⚠️ *Pendentes s/ Cadastro ({len(sem_cad)}):*\n   NFs: {_fmt_lista(sem_cad)}")
        if controlados:
            secoes.append(f"💊 *Controlados / Manual ({len(controlados)}):*\n   NFs: {_fmt_lista(controlados)}")
        if erros:
            secoes.append(f"❌ *Outros Erros ({len(erros)}):*\n   NFs: {_fmt_lista(erros)}")
        if inexistentes:
            secoes.append(f"🔎 *Notas Inexistentes ({len(inexistentes)}):*\n   NFs: {_fmt_lista(inexistentes)}")
        if duplicadas:
            secoes.append(f"🔁 *Duplicadas ({len(duplicadas)}):*\n   NFs: {_fmt_lista(duplicadas)}")
        if sem_boleto:
            secoes.append(f"🧾 *Sem Boleto ({len(sem_boleto)}):*\n   NFs: {_fmt_lista(sem_boleto)}")
        if boletos_div:
            secoes.append(f"💰 *Boletos Divergentes ({len(boletos_div)}):*\n   NFs: {_fmt_lista(boletos_div)}")

        if not secoes:
            return None

        hora = datetime.now().strftime("%H:%M")
        return f"📊 *Relatório Horário — Lançador de Notas* ({hora})\n\n" + "\n\n".join(secoes)

    def _enviar_relatorio_horario_whatsapp(self, zap, regras_ou_destino=None) -> bool:
        """Envia o resumo horário consolidado para os contatos inscritos em 'relatorio_horario'."""
        regras = self._normalizar_regras_para_envio(regras_ou_destino)
        destinos = obter_destinos_por_tipo_alerta(regras, "relatorio_horario")
        if not destinos:
            return False
        try:
            msg = self._montar_mensagem_relatorio_horario()
            if not msg:
                return False
            algum_enviado = False
            for destino in destinos:
                if self._despachar_alerta_ou_enfileirar(zap, destino, msg):
                    algum_enviado = True
                    print(f"[WhatsApp - Relatório Horário] Resumo enviado para '{destino}'.")
            return algum_enviado
        except Exception as err:
            print(f"[WhatsApp - Relatório Horário] Aviso ao enviar resumo: {err}")
            return False

    def _processar_avisos_programados_grupo(
        self,
        zap,
        agora: Optional[datetime] = None,
        estado_path: Optional[Path] = None,
    ) -> Optional[str]:
        """
        Verifica os horários individuais configurados em cada aviso ativo (tolerância de 15 min, 1x por dia)
        e envia a mensagem correspondente para o Grupo Exclusivo (ou destino opcional).
        """
        avisos, horarios_legado, destino_custom = self._obter_config_avisos_atual()
        avisos_ativos = [
            a
            for a in avisos
            if isinstance(a, dict) and a.get("ativo", True) and str(a.get("texto", "")).strip()
        ]
        if not avisos_ativos:
            return None

        destino = (destino_custom or "").strip() or (self._chat_alvo_cache or "").strip()
        if not destino:
            return None

        agora_dt = agora or datetime.now()
        hoje_str = agora_dt.strftime("%Y-%m-%d")
        arq_estado = estado_path or (DATA_DIR / "avisos_estado.json")

        estado = {"data": hoje_str, "disparados": []}
        if arq_estado.exists():
            try:
                lido = json.loads(arq_estado.read_text(encoding="utf-8"))
                if isinstance(lido, dict):
                    if lido.get("data") == hoje_str and isinstance(lido.get("disparados"), list):
                        estado["disparados"] = [str(h) for h in lido["disparados"]]
            except Exception:
                pass

        for idx, aviso in enumerate(avisos_ativos):
            texto_aviso = str(aviso.get("texto", "")).strip()
            horarios_aviso = aviso.get("horarios") or horarios_legado or []
            if not horarios_aviso:
                continue
            assinatura_msg = hashlib.md5(texto_aviso.encode("utf-8")).hexdigest()[:8]

            for horario in horarios_aviso:
                chave_disparo = f"{assinatura_msg}@{horario}"
                if chave_disparo in estado["disparados"]:
                    continue
                try:
                    alvo_dt = datetime.strptime(f"{hoje_str} {horario}", "%Y-%m-%d %H:%M")
                except ValueError:
                    continue
                diff_min = (agora_dt - alvo_dt).total_seconds() / 60.0
                if 0.0 <= diff_min <= 15.0:
                    self._despachar_alerta_ou_enfileirar(zap, destino, texto_aviso)
                    estado["disparados"].append(chave_disparo)
                    try:
                        escrever_json_atomico(arq_estado, estado)
                    except Exception:
                        pass
                    print(
                        f"[WhatsApp - Aviso Programado] 📢 Aviso #{idx + 1} ({horario}) enviado para '{destino}'."
                    )
                    return texto_aviso
        return None

    def _atualizar_metricas(self):
        try:
            stats = obter_resumo_estatisticas()
            total_pendentes = (
                stats.get("pendente", 0)
                + stats.get("aguardando_retry", 0)
                + stats.get("verificar_duplicidade", 0)
            )
            self.card_pendentes.config(text=str(total_pendentes))
            self.card_lancadas.config(text=str(stats.get("lancado", 0)))
            tot_duplicadas = max(
                stats.get("duplicada_erp", 0),
                self._contar_linhas_relatorio("duplicidades.csv"),
            )
            self.card_duplicadas.config(text=str(tot_duplicadas))
            self.card_sem_cadastro.config(text=str(stats.get("produto_sem_cadastro", 0)))
            self.card_controlados.config(text=str(stats.get("medicamento_controlado", 0)))
            self.card_inexistentes.config(text=str(stats.get("nota_inexistente", 0)))
            self.card_erros.config(text=str(stats.get("erro", 0)))

            tot_sem_boleto = self._contar_linhas_relatorio("notas_sem_boleto.csv")
            tot_boletos_div = self._contar_linhas_relatorio("boletos_divergentes.csv")
            self.card_sem_boleto.config(text=str(tot_sem_boleto))
            self.card_boletos_div.config(text=str(tot_boletos_div))

            # Atualizar Lista Visual da Fila de Pendentes (preservando seleção atual)
            sel_atual = self.list_pendentes.curselection()
            id_selecionado = (
                self._pendentes_ids_visiveis[sel_atual[0]]
                if sel_atual and 0 <= sel_atual[0] < len(self._pendentes_ids_visiveis)
                else None
            )
            pendentes = obter_notas_pendentes(incluir_em_cooldown=True)
            self._pendentes_ids_visiveis = [nota.get("id_unico", "") for nota in pendentes]
            self.list_pendentes.delete(0, tk.END)
            for idx_p, nota in enumerate(pendentes):
                num = nota.get("numero_nota", "")
                origem = nota.get("origem_contato", "WhatsApp")
                if nota.get("status") == "aguardando_retry":
                    prox_tentativa = min(int(nota.get("tentativas") or 1) + 1, 3)
                    self.list_pendentes.insert(
                        tk.END, f"• NF {num}  (Tentativa {prox_tentativa}/3 - {origem})"
                    )
                elif nota.get("status") == "verificar_duplicidade":
                    self.list_pendentes.insert(
                        tk.END, f"• NF {num}  (Conferindo ERP - {origem})"
                    )
                else:
                    self.list_pendentes.insert(tk.END, f"• NF {num}  ({origem})")
                if id_selecionado and nota.get("id_unico") == id_selecionado:
                    self.list_pendentes.selection_set(idx_p)

            self.lbl_info_fila.config(text=f"Total na fila: {len(pendentes)}")

        except Exception:
            pass

    def _agendar_metricas(self):
        """Mantém um único agendador periódico a cada 5s na thread principal."""
        self._atualizar_metricas()
        self.after(5000, self._agendar_metricas)

    def _processar_fila_logs(self):
        inseriu = False
        while not self.fila_logs.empty():
            try:
                texto = self.fila_logs.get_nowait()
                for parte in str(texto).splitlines(keepends=True):
                    sev = classificar_severidade_linha(parte)
                    if sev == "normal":
                        self.txt_logs.insert(tk.END, parte)
                    else:
                        self.txt_logs.insert(tk.END, parte, sev)
                inseriu = True
            except queue.Empty:
                break

        if inseriu:
            try:
                total_linhas = int(self.txt_logs.index("end-1c").split(".")[0])
                if total_linhas > 1500:
                    excesso = total_linhas - 1500
                    self.txt_logs.delete("1.0", f"{excesso + 1}.0")
            except Exception:
                pass
            self.txt_logs.see(tk.END)

        self.after(100, self._processar_fila_logs)

    def _salvar_configuracoes_interface(self):
        """Grava no .env as credenciais e parâmetros digitados na interface."""
        try:
            regras = self._obter_regras_alerta_atual()
            legado_ativos = ", ".join(r["destino"] for r in regras if r.get("ativo", True))
            avisos_grp, horarios_grp, destino_grp = self._obter_config_avisos_atual()
            dados = {
                "ERP_URL": self.var_erp_url.get().strip(),
                "ERP_USUARIO": self.var_erp_usuario.get().strip(),
                "ERP_SENHA": self.var_erp_senha.get().strip(),
                "WHATSAPP_ALERTA": legado_ativos,
                "WHATSAPP_ALERTAS_REGRAS": serializar_regras_alertas(regras),
                "WHATSAPP_AVISOS_REGRAS": serializar_avisos_grupo(avisos_grp),
                "WHATSAPP_AVISOS_HORARIOS": ", ".join(horarios_grp),
                "WHATSAPP_AVISOS_DESTINO": destino_grp,
                "WHATSAPP_CHAT_ALVO": self.var_whatsapp_chat.get().strip(),
                "WHATSAPP_IGNORAR": self.var_whatsapp_ignorar.get().strip(),
                "MODO_TESTE": "true" if self.var_modo_teste.get() else "false",
                "AUTO_INICIAR_CONTINUO": "true" if self.var_auto_iniciar.get() else "false",
                "BACKUP_ESPELHO_DIR": self.var_backup_espelho.get().strip(),
                "EMAIL_SMTP_HOST": self.var_email_host.get().strip(),
                "EMAIL_REMETENTE": self.var_email_remetente.get().strip(),
                "EMAIL_SENHA": self.var_email_senha.get().strip(),
                "EMAIL_DESTINATARIO": self.var_email_destinatario.get().strip(),
            }
            try:
                dados["EMAIL_SMTP_PORT"] = str(max(1, int(self.var_email_porta.get())))
            except (tk.TclError, ValueError):
                pass
            try:
                dados["LIMITE_NOTAS_POR_EXECUCAO"] = str(self.var_limite_notas.get())
            except tk.TclError:
                pass
            try:
                dados["INTERVALO_MONITORAMENTO_SEGUNDOS"] = str(self.var_intervalo.get())
            except tk.TclError:
                pass
            try:
                dados["INTERVALO_CONCILIACAO_MINUTOS"] = str(max(0, int(self.var_intervalo_conciliacao.get())))
            except (tk.TclError, ValueError):
                pass
            try:
                dados["INTERVALO_RELATORIO_MINUTOS"] = str(max(0, int(self.var_intervalo_relatorio.get())))
            except (tk.TclError, ValueError):
                pass
            try:
                dados["LIMITE_RECHECAGEM_HORAS"] = str(max(0, int(self.var_limite_rechecagem_horas.get())))
            except (tk.TclError, ValueError):
                pass
            salvar_env(dados)
        except Exception as e:
            print(f"[Painel] Aviso ao salvar configurações: {e}")

    def _ao_fechar(self):
        self._salvar_configuracoes_interface()
        encerrar = True
        if self.esta_executando:
            encerrar = messagebox.askyesno(
                "Encerrar",
                "A automação ainda está rodando. Deseja realmente parar e sair?",
            )
            if encerrar:
                self.evento_parar.set()
        if not encerrar:
            return
        executar_backup()
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        sys.stdout = self.stdout_original
        sys.stderr = self.stderr_original
        self.destroy()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Lançador de Notas — Painel de Automação")
    parser.add_argument(
        "--auto-iniciar",
        action="store_true",
        help="Inicia o monitoramento contínuo automaticamente ao abrir a janela.",
    )
    args, _ = parser.parse_known_args(argv)

    lock = InstanciaUnicaLock(DATA_DIR / "app.lock")
    if not lock.adquirir():
        aviso_root = tk.Tk()
        aviso_root.withdraw()
        try:
            messagebox.showwarning(
                "Instância Já em Execução",
                "O Lançador de Notas já está aberto neste computador.\n"
                "Verifique a janela aberta na barra de tarefas antes de iniciar outro processo.",
                parent=aviso_root,
            )
        finally:
            aviso_root.destroy()
        return

    try:
        app = App()
        if args.auto_iniciar or app.var_auto_iniciar.get():
            app.after(3000, app._iniciar_continuo)
        app.mainloop()
    finally:
        lock.liberar()


if __name__ == "__main__":
    main()
