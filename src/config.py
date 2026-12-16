import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from dotenv import load_dotenv

# Diretório base do projeto (relativo e portátil)
BASE_DIR = Path(__file__).resolve().parent.parent

# Diretórios estruturais
DATA_DIR = BASE_DIR / "data"
LOGS_DIR = DATA_DIR / "logs"
REPORTS_DIR = BASE_DIR / "reports"
ERROS_PRINTS_DIR = REPORTS_DIR / "erros_prints"
SESSIONS_DIR = BASE_DIR / "sessions"
WHATSAPP_SESSION_DIR = SESSIONS_DIR / "whatsapp"
ERP_SESSION_DIR = SESSIONS_DIR / "erp"

# Caminho do banco SQLite local
DB_PATH = DATA_DIR / "notas.db"

# Garantir existência automática das pastas necessárias
for directory in (DATA_DIR, LOGS_DIR, REPORTS_DIR, ERROS_PRINTS_DIR, SESSIONS_DIR, WHATSAPP_SESSION_DIR, ERP_SESSION_DIR):
    directory.mkdir(parents=True, exist_ok=True)

# Carregar variáveis do .env (se existir)
load_dotenv(BASE_DIR / ".env")

# Configurações de execução
MODO_TESTE = os.getenv("MODO_TESTE", "true").strip().lower() in ("true", "1", "yes", "sim")
AUTO_INICIAR_CONTINUO = os.getenv("AUTO_INICIAR_CONTINUO", "false").strip().lower() in ("true", "1", "yes", "sim")
LIMITE_NOTAS_POR_EXECUCAO = int(os.getenv("LIMITE_NOTAS_POR_EXECUCAO", "1"))
INTERVALO_MONITORAMENTO_SEGUNDOS = int(os.getenv("INTERVALO_MONITORAMENTO_SEGUNDOS", "10"))
INTERVALO_CONCILIACAO_MINUTOS = max(0, int(os.getenv("INTERVALO_CONCILIACAO_MINUTOS", "30") or "30"))
INTERVALO_RELATORIO_MINUTOS = max(0, int(os.getenv("INTERVALO_RELATORIO_MINUTOS", "60") or "60"))
LIMITE_RECHECAGEM_HORAS = max(0, int(os.getenv("LIMITE_RECHECAGEM_HORAS", "48") or "48"))

# Alertas de emergência por E-mail (SMTP - opcional)
EMAIL_SMTP_HOST = os.getenv("EMAIL_SMTP_HOST", "smtp.gmail.com").strip()
EMAIL_SMTP_PORT = int(os.getenv("EMAIL_SMTP_PORT", "587") or "587")
EMAIL_REMETENTE = os.getenv("EMAIL_REMETENTE", "").strip()
EMAIL_SENHA = os.getenv("EMAIL_SENHA", "").strip()
EMAIL_DESTINATARIO = os.getenv("EMAIL_DESTINATARIO", "").strip()

# Configurações do WhatsApp Web
WHATSAPP_CHAT_ALVO = os.getenv("WHATSAPP_CHAT_ALVO", "").strip()
WHATSAPP_IGNORAR = os.getenv("WHATSAPP_IGNORAR", "").strip()
WHATSAPP_ALERTA = os.getenv("WHATSAPP_ALERTA", "").strip()
WHATSAPP_ALERTAS_REGRAS = os.getenv("WHATSAPP_ALERTAS_REGRAS", "").strip()

TIPOS_ALERTA_WHATSAPP = [
    ("produto_sem_cadastro", "Prod. s/ Cadastro", "Nota com produto sem cadastro no ERP"),
    ("medicamento_controlado", "Med. Controlado / MS", "Medicamento controlado ou MS pendente"),
    ("nota_inexistente", "Nota Inexistente", "NF não encontrada no ERP"),
    ("erro", "Outros Erros", "Falha técnica ou erro inesperado no lançamento"),
    ("boleto_divergente", "Boleto Divergente", "Boleto com valor maior que o da nota"),
    ("relatorio_horario", "Relatório Periódico", "Resumo periódico consolidado de pendências"),
]
CHAVES_TIPOS_ALERTA = [item[0] for item in TIPOS_ALERTA_WHATSAPP]


def normalizar_hora_hhmm(valor: Any) -> str:
    """Normaliza horário no formato HH:MM; retorna '' se vazio ou inválido."""
    bruto = str(valor or "").strip()
    if not bruto:
        return ""
    m = re.match(r"^(\d{1,2})\s*[:hH]\s*(\d{1,2})$", bruto)
    if not m:
        return ""
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return f"{hh:02d}:{mm:02d}"
    return ""


def _normalizar_lista_regras(itens: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normaliza e deduplica regras de destinatários de alerta no WhatsApp."""
    validos = set(CHAVES_TIPOS_ALERTA)
    vistos = set()
    resultado: List[Dict[str, Any]] = []
    for item in itens:
        if not isinstance(item, dict):
            continue
        destino = str(item.get("destino", "")).strip()
        if not destino:
            continue
        chave_dest = destino.lower()
        if chave_dest in vistos:
            continue
        vistos.add(chave_dest)
        raw_tipos = item.get("tipos", CHAVES_TIPOS_ALERTA)
        if isinstance(raw_tipos, str):
            raw_tipos = [raw_tipos]
        tipos_set = {str(t).strip() for t in raw_tipos if str(t).strip() in validos}
        tipos_ord = [k for k in CHAVES_TIPOS_ALERTA if k in tipos_set]
        hora_inicio = normalizar_hora_hhmm(item.get("hora_inicio", ""))
        hora_fim = normalizar_hora_hhmm(item.get("hora_fim", ""))
        if not (hora_inicio and hora_fim):
            hora_inicio = ""
            hora_fim = ""
        resultado.append(
            {
                "destino": destino,
                "ativo": bool(item.get("ativo", True)),
                "tipos": tipos_ord,
                "hora_inicio": hora_inicio,
                "hora_fim": hora_fim,
            }
        )
    return resultado


def parsear_regras_alertas(regras_raw: str = "", legado_alerta: str = "") -> List[Dict[str, Any]]:
    """Lê regras JSON de alertas por destinatário; se ausente, migra o campo legado WHATSAPP_ALERTA."""
    bruto = (regras_raw or "").strip()
    if bruto:
        try:
            dados = json.loads(bruto)
            if isinstance(dados, list):
                return _normalizar_lista_regras(dados)
        except Exception:
            pass

    legado = (legado_alerta or "").strip()
    if not legado:
        return []
    partes = [p.strip() for p in legado.replace(";", ",").split(",") if p.strip()]
    return _normalizar_lista_regras(
        [{"destino": p, "ativo": True, "tipos": list(CHAVES_TIPOS_ALERTA)} for p in partes]
    )


def serializar_regras_alertas(regras: List[Dict[str, Any]]) -> str:
    """Serializa as regras de alertas em JSON compacto de uma única linha para o .env."""
    normalizadas = _normalizar_lista_regras(regras)
    return json.dumps(normalizadas, ensure_ascii=False, separators=(",", ":"))


def regra_no_horario_permitido(regra: Dict[str, Any], agora: Optional[datetime] = None) -> bool:
    """Verifica se a regra está dentro da janela [hora_inicio, hora_fim]. Sem janela = 24h."""
    if not isinstance(regra, dict):
        return False
    ini_str = normalizar_hora_hhmm(regra.get("hora_inicio", ""))
    fim_str = normalizar_hora_hhmm(regra.get("hora_fim", ""))
    if not ini_str or not fim_str:
        return True
    agora_dt = agora or datetime.now()
    atual_min = agora_dt.hour * 60 + agora_dt.minute
    ini_h, ini_m = map(int, ini_str.split(":"))
    fim_h, fim_m = map(int, fim_str.split(":"))
    ini_min = ini_h * 60 + ini_m
    fim_min = fim_h * 60 + fim_m
    if ini_min <= fim_min:
        return ini_min <= atual_min <= fim_min
    return atual_min >= ini_min or atual_min <= fim_min


def obter_destinos_por_tipo_alerta(
    regras: List[Dict[str, Any]],
    tipo_alerta: str,
    agora: Optional[datetime] = None,
) -> List[str]:
    """Retorna todos os destinatários ativos, no horário permitido e inscritos no tipo de alerta."""
    destinos: List[str] = []
    vistos = set()
    for regra in regras or []:
        if not isinstance(regra, dict) or not regra.get("ativo", True):
            continue
        if not regra_no_horario_permitido(regra, agora=agora):
            continue
        destino = str(regra.get("destino", "")).strip()
        if not destino or destino.lower() in vistos:
            continue
        if tipo_alerta in (regra.get("tipos") or []):
            vistos.add(destino.lower())
            destinos.append(destino)
    return destinos


def formatar_resumo_regras_alertas(regras: List[Dict[str, Any]]) -> str:
    """Gera texto curto com o resumo dos destinatários e quantidade de alertas selecionados."""
    ativos = [r for r in (regras or []) if isinstance(r, dict) and r.get("ativo", True) and str(r.get("destino", "")).strip()]
    if not ativos:
        inativos = [r for r in (regras or []) if isinstance(r, dict) and str(r.get("destino", "")).strip()]
        if inativos:
            return f"{len(inativos)} pausado(s) (nenhum ativo)"
        return "Nenhum destinatário configurado"
    total_tipos = len(CHAVES_TIPOS_ALERTA)
    trechos = []
    for r in ativos:
        ini = r.get("hora_inicio") or ""
        fim = r.get("hora_fim") or ""
        jan = f" {ini}-{fim}" if ini and fim else ""
        trechos.append(f"{r['destino']} ({len(r.get('tipos') or [])}/{total_tipos}{jan})")
    if len(trechos) <= 2:
        return ", ".join(trechos)
    return f"{len(ativos)} contatos: {', '.join(trechos[:2])} (+{len(ativos) - 2})"


# Avisos periódicos programados para o grupo do WhatsApp
WHATSAPP_AVISOS_REGRAS = os.getenv("WHATSAPP_AVISOS_REGRAS", "").strip()
WHATSAPP_AVISOS_HORARIOS = os.getenv("WHATSAPP_AVISOS_HORARIOS", "").strip()
WHATSAPP_AVISOS_DESTINO = os.getenv("WHATSAPP_AVISOS_DESTINO", "").strip()


def normalizar_texto_comparacao(texto: str) -> str:
    """Normaliza texto removendo emojis de tecla (1️⃣..9️⃣), formatação (*, _, ~, `) e símbolos."""
    if not texto:
        return ""
    sem_keycaps = re.sub(r"[0-9#*]\ufe0f?\u20e3", " ", str(texto))
    limpo = re.sub(r"[*_~`]+", "", sem_keycaps).lower()
    tokens = re.findall(r"[0-9a-zà-ÿ]+", limpo)
    return " ".join(tokens)


def _normalizar_horarios_item(horarios_raw: Any) -> List[str]:
    """Normaliza lista ou string de horários de um aviso individual para ['HH:MM', ...]."""
    if isinstance(horarios_raw, (list, tuple, set)):
        joined = ", ".join(str(h) for h in horarios_raw if h is not None)
        return parsear_horarios_fixos(joined)
    if isinstance(horarios_raw, str):
        return parsear_horarios_fixos(horarios_raw)
    return []


def parsear_avisos_grupo(regras_raw: str = "") -> List[Dict[str, Any]]:
    """Lê a lista JSON de avisos programados [{texto, horarios, ativo}]."""
    bruto = (regras_raw or "").strip()
    if not bruto:
        return []
    try:
        dados = json.loads(bruto)
    except Exception:
        return []
    if not isinstance(dados, list):
        return []
    resultado: List[Dict[str, Any]] = []
    for item in dados:
        if not isinstance(item, dict):
            continue
        texto = str(item.get("texto", "")).replace("\r\n", "\n").strip()
        if not texto:
            continue
        horarios = _normalizar_horarios_item(item.get("horarios"))
        resultado.append({"texto": texto, "horarios": horarios, "ativo": bool(item.get("ativo", True))})
    return resultado


def serializar_avisos_grupo(avisos: List[Dict[str, Any]]) -> str:
    """Serializa os avisos programados em JSON compacto de uma única linha para o .env."""
    normalizados = []
    for item in avisos or []:
        if not isinstance(item, dict):
            continue
        texto = str(item.get("texto", "")).replace("\r\n", "\n").strip()
        if not texto:
            continue
        horarios = _normalizar_horarios_item(item.get("horarios"))
        normalizados.append({"texto": texto, "horarios": horarios, "ativo": bool(item.get("ativo", True))})
    return json.dumps(normalizados, ensure_ascii=False, separators=(",", ":"))


def parsear_horarios_fixos(horarios_raw: str = "") -> List[str]:
    """Extrai horários válidos (HH:MM) separados por vírgula/ponto e vírgula, ordenados e sem duplicidade."""
    bruto = (horarios_raw or "").replace(";", ",")
    encontrados = set()
    for parte in bruto.split(","):
        item = parte.strip()
        m = re.match(r"^(\d{1,2})\s*[:hH]\s*(\d{1,2})$", item)
        if not m:
            continue
        hh, mm = int(m.group(1)), int(m.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            encontrados.add(f"{hh:02d}:{mm:02d}")
    return sorted(encontrados)


def formatar_resumo_avisos_grupo(
    avisos: List[Dict[str, Any]],
    horarios: Optional[List[str]] = None,
    destino: str = "",
) -> str:
    """Gera resumo curto para exibir na aba Configurações."""
    ativos = [a for a in (avisos or []) if isinstance(a, dict) and a.get("ativo", True) and str(a.get("texto", "")).strip()]
    if not avisos:
        return "Nenhum aviso configurado"
    if not ativos:
        return f"{len(avisos)} pausado(s) (nenhum ativo)"
    horarios_unicos = sorted(
        {h for a in ativos for h in _normalizar_horarios_item(a.get("horarios"))}
    )
    if not horarios_unicos and horarios:
        horarios_unicos = sorted({h for h in horarios if h})
    hrs_txt = (
        ", ".join(horarios_unicos[:3]) + (f" (+{len(horarios_unicos) - 3})" if len(horarios_unicos) > 3 else "")
        if horarios_unicos
        else "sem horários"
    )
    dest_info = f" -> {destino.strip()}" if (destino or "").strip() else ""
    return f"{len(ativos)} aviso(s) | {hrs_txt}{dest_info}"

# Configurações do ERP
ERP_URL = os.getenv("ERP_URL", "").strip()
ERP_USUARIO = os.getenv("ERP_USUARIO", "").strip()
ERP_SENHA = os.getenv("ERP_SENHA", "").strip()

# Configurações de Atualização Automática (GitHub)
GITHUB_REPO = os.getenv("GITHUB_REPO", "prethon/LancadorNotasTrier").strip()

# Pasta espelho opcional para redundância externa de backups (ex: OneDrive / Google Drive / rede)
BACKUP_ESPELHO_DIR = os.getenv("BACKUP_ESPELHO_DIR", "").strip()


def salvar_env(novos_dados: dict) -> None:
    """Atualiza ou cria o arquivo .env mantendo as variáveis persistentes."""
    env_file = BASE_DIR / ".env"
    linhas_existentes = []
    chaves_atualizadas = set()

    if env_file.exists():
        try:
            with open(env_file, "r", encoding="utf-8") as f:
                linhas_existentes = f.readlines()
        except Exception:
            linhas_existentes = []

    novas_linhas = []
    for l in linhas_existentes:
        l_strip = l.strip()
        if "=" in l_strip and not l_strip.startswith("#"):
            chave = l_strip.split("=", 1)[0].strip()
            if chave in novos_dados:
                novas_linhas.append(f"{chave}={novos_dados[chave]}\n")
                chaves_atualizadas.add(chave)
                continue
        novas_linhas.append(l)

    for chave, valor in novos_dados.items():
        os.environ[chave] = str(valor)
        if chave not in chaves_atualizadas:
            novas_linhas.append(f"{chave}={valor}\n")

    try:
        with open(env_file, "w", encoding="utf-8") as f:
            f.writelines(novas_linhas)
    except Exception as e:
        print(f"[Config] Aviso ao salvar .env: {e}")

