import json
import time
import re
from datetime import datetime
from pathlib import Path
from typing import Tuple, List, Optional, Dict, Any
from playwright.sync_api import sync_playwright, BrowserContext, Page
from .config import (
    WHATSAPP_SESSION_DIR,
    WHATSAPP_CHAT_ALVO,
    WHATSAPP_IGNORAR,
    ERROS_PRINTS_DIR,
    MODO_TESTE,
    DATA_DIR,
    normalizar_texto_comparacao,
)
from .extractor import extrair_numeros_notas
from .database import (
    inserir_nota,
    obter_status_nota,
    agendar_verificacao_duplicidade,
    enfileirar_pendencia_whatsapp,
)
from .diagnostics import registrar_excecao_log, salvar_screenshot_diagnostico
from .resilience import escrever_json_atomico
from .reporter import registrar_duplicidade

MENSAGENS_REENVIO_PENDENTE: Dict[str, str] = {
    "produto_sem_cadastro": (
        "⏳ Calma! A *NF {num}* já foi recebida e ainda não foi lançada porque está "
        "*aguardando cadastro de produto* no sistema."
    ),
    "medicamento_controlado": (
        "⏳ Calma! A *NF {num}* já foi recebida e ainda não foi lançada porque é "
        "*medicamento controlado* (aguardando lançamento manual)."
    ),
    "nota_inexistente": (
        "⏳ Calma! A *NF {num}* ainda não foi lançada porque *ainda não apareceu no sistema* "
        "(seguimos conferindo automaticamente)."
    ),
    "erro": (
        "⏳ Calma! A *NF {num}* já está registrada e ainda não foi lançada porque teve uma "
        "*pendência no lançamento* (seguimos acompanhando)."
    ),
    "pendente": (
        "⏳ Calma! A *NF {num}* já está na fila e está sendo processada pelo sistema."
    ),
    "aguardando_retry": (
        "⏳ Calma! A *NF {num}* já está na fila e terá nova tentativa automática em instantes."
    ),
    "verificar_duplicidade": (
        "⏳ Calma! A *NF {num}* já está sendo conferida no sistema."
    ),
}


def obter_mensagem_reenvio_pendente(status_atual: Optional[str], numero_nota: str) -> Optional[str]:
    """Retorna a mensagem de tranquilização quando uma NF ainda pendente é reenviada no WhatsApp."""
    if not status_atual:
        return None
    template = MENSAGENS_REENVIO_PENDENTE.get(str(status_atual).strip())
    if not template:
        return None
    return template.format(num=str(numero_nota).strip())


CHECKPOINT_FILE = DATA_DIR / "whatsapp_checkpoint.json"

MENSAGENS_RESPOSTA_GRUPO: Dict[str, str] = {
    "produto_sem_cadastro": (
        "⚠️ Essa nota possui itens sem cadastro no sistema e será lançada "
        "posteriormente assim que o cadastro for concluído."
    ),
    "nota_inexistente": (
        "🔎 Essa nota ainda não chegou no sistema. Por favor, confira se o número foi "
        "digitado corretamente (se estiver certo, basta aguardar e enviar novamente mais tarde)."
    ),
    "duplicada_erp": "🔁 Essa nota já foi lançada antes no sistema.",
    "medicamento_controlado": (
        "💊 Essa nota contém medicamento controlado/antimicrobiano com pendência de "
        "MS/Lote e foi abortada — precisa ser lançada manualmente."
    ),
}


def obter_mensagem_resposta_grupo(status: str) -> Optional[str]:
    """Retorna a frase de resposta padrão no grupo para avisos úteis à loja."""
    return MENSAGENS_RESPOSTA_GRUPO.get((status or "").strip())


class WhatsAppMonitor:
    def __init__(
        self,
        headless: Optional[bool] = None,
        playwright_instance=None,
        chats_ignorar: Optional[str] = None,
        chat_alvo: Optional[str] = None,
        avisos_grupo: Optional[List[Dict[str, Any]]] = None,
    ):
        if headless is None:
            self.headless = not MODO_TESTE
        else:
            self.headless = headless

        self._external_playwright = playwright_instance is not None
        self._playwright = playwright_instance
        self.chats_ignorar = WHATSAPP_IGNORAR if chats_ignorar is None else chats_ignorar
        self.chat_alvo = WHATSAPP_CHAT_ALVO if chat_alvo is None else chat_alvo.strip()
        self.avisos_grupo: List[Dict[str, Any]] = list(avisos_grupo or [])
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        self._ciclo_varredura = 0
        self.status_conexao: str = "desconhecido"
        self._ciclos_sem_conexao: int = 0

    def _obter_lista_ignorados(self) -> List[str]:
        """Retorna a lista normalizada de nomes de grupos/chats a ignorar."""
        raw = (self.chats_ignorar or "").replace(";", ",")
        return [item.strip().lower() for item in raw.split(",") if item.strip()]

    def _chat_esta_ignorado(self, nome_chat: str) -> bool:
        """Verifica se o chat/grupo corresponde a algum item da lista de ignorados."""
        if not nome_chat:
            return False
        nome_norm = nome_chat.strip().lower()
        for termo in self._obter_lista_ignorados():
            if termo in nome_norm:
                return True
        return False

    def __enter__(self):
        self.iniciar()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.fechar()

    def _fechar_contexto_atual(self) -> None:
        """Fecha com segurança o contexto Chromium anterior para não deixar processos zumbis."""
        if self.context is not None:
            try:
                self.context.close()
            except Exception:
                pass
            self.context = None
        self.page = None

    def _fechar_abas_extras(self) -> None:
        """Fecha eventuais abas extras abertas no navegador do WhatsApp para poupar RAM."""
        try:
            if not self.context or not self.page:
                return
            for pg in list(self.context.pages):
                if pg is not self.page and not pg.is_closed():
                    try:
                        pg.close()
                    except Exception:
                        pass
        except Exception:
            pass

    def iniciar(self) -> None:
        """Inicializa o navegador com perfil persistente para manter a sessão salva."""
        self._fechar_contexto_atual()
        if not self._playwright:
            self._playwright = sync_playwright().start()

        args = [
            "--disable-blink-features=AutomationControlled",
            "--no-default-browser-check",
            "--disable-infobars",
            "--disable-dev-shm-usage",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-default-apps",
            "--disable-sync",
            "--metrics-recording-only",
            "--mute-audio",
        ]
        if self.headless:
            args.append("--disable-gpu")
        user_agent_desktop = (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        )
        self.context = self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(WHATSAPP_SESSION_DIR),
            headless=self.headless,
            viewport={"width": 1280, "height": 800},
            user_agent=user_agent_desktop,
            locale="pt-BR",
            args=args,
        )
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()

    def abrir_e_garantir_login(self, timeout_login: int = 120) -> bool:
        """Acessa o WhatsApp Web e aguarda autenticação."""
        print("[WhatsApp] Acessando web.whatsapp.com...")
        self.page.goto("https://web.whatsapp.com", wait_until="load")

        seletor_painel_conversas = "#pane-side, div[aria-label='Lista de conversas'], div[role='grid']"
        seletor_qrcode = "canvas[aria-label='Scan me!'], div[data-ref]"

        tempo_inicial = time.time()
        ultimo_aviso = tempo_inicial
        print("[WhatsApp] Verificando sessão...")

        while time.time() - tempo_inicial < timeout_login:
            if self.page.locator(seletor_painel_conversas).count() > 0:
                print("[WhatsApp] Sessão autenticada e pronta para uso!")
                self.status_conexao = "conectado"
                self._ciclos_sem_conexao = 0
                self._fechar_modais_whatsapp()
                return True

            if self.page.locator(seletor_qrcode).count() > 0:
                self.status_conexao = "qr_code"
                if self.headless:
                    print("[WhatsApp] ⚠️ QR Code necessário! Marque 'Modo Teste (Navegador Visível)' para escanear o QR Code.")
                else:
                    print("[WhatsApp] Aguardando escaneamento do QR Code no navegador aberto...")
                time.sleep(3)
                continue

            agora = time.time()
            if agora - ultimo_aviso >= 15:
                ultimo_aviso = agora
                try:
                    txt_body = self.page.inner_text("body")[:200].replace("\n", " ").strip()
                    if "google chrome" in txt_body.lower() or "atualize" in txt_body.lower():
                        print(f"[WhatsApp] ⚠️ Aviso do navegador: {txt_body}")
                    else:
                        print("[WhatsApp] Ainda carregando WhatsApp Web em segundo plano...")
                except Exception:
                    print("[WhatsApp] Ainda carregando WhatsApp Web em segundo plano...")

            time.sleep(1)

        if self.status_conexao != "qr_code":
            self.status_conexao = "sem_conexao"
        print("[WhatsApp] Tempo limite excedido para autenticação no WhatsApp Web.")
        salvar_screenshot_diagnostico(
            self.page,
            "zap_login_timeout",
            diretorio=ERROS_PRINTS_DIR,
            rotulo_log="WhatsApp",
        )
        return False

    def _fechar_modais_whatsapp(self) -> None:
        """Fecha popups/modais do WhatsApp Web (ex: 'Continuar', 'Novidades') que bloqueiam cliques."""
        try:
            modal = self.page.locator("div[role='dialog'][aria-modal='true']")
            if modal.count() == 0:
                return

            print("[WhatsApp] Popup/modal detectado na tela. Tentando fechar automaticamente...")
            botoes_dispensa = modal.first.locator(
                "button:has-text('Continuar'), button:has-text('OK'), button:has-text('Ok'), "
                "button:has-text('Entendi'), button:has-text('Fechar'), button:has-text('Agora não'), "
                "button[aria-label='Fechar'], button[aria-label='Close']"
            )
            if botoes_dispensa.count() > 0:
                botoes_dispensa.first.click(timeout=3000)
                time.sleep(0.8)

            if self.page.locator("div[role='dialog'][aria-modal='true']").count() > 0:
                self.page.keyboard.press("Escape")
                time.sleep(0.8)
        except Exception:
            pass

    def _limpar_busca_whatsapp(self) -> None:
        """Limpa o campo de pesquisa lateral para que a lista de conversas não fique filtrada."""
        try:
            btn_limpar = self.page.locator(
                "button[aria-label*='Cancelar pesquisa'], button[aria-label*='Limpar'], "
                "span[data-icon='x-alt'], span[data-icon='search-close']"
            )
            if btn_limpar.count() > 0 and btn_limpar.first.is_visible():
                btn_limpar.first.click(timeout=2000)
                time.sleep(0.4)
                return

            campo_busca = self.page.locator(
                "#side div[contenteditable='true'][role='textbox'], "
                "#side div[contenteditable='true'][data-tab='3'], "
                "div[contenteditable='true'][data-tab='3'], "
                "div[aria-label*='Caixa de texto de pesquisa'], "
                "div[aria-label='Pesquisar texto da caixa']"
            )
            if campo_busca.count() > 0:
                campo_busca.first.click(timeout=2000)
                self.page.keyboard.press("ControlOrMeta+a")
                self.page.keyboard.press("Backspace")
                time.sleep(0.3)
        except Exception:
            pass

    def _chat_corresponde_destino(self, chat_atual: str, destino: str) -> bool:
        """Confirma se o chat aberto corresponde ao contato/número de destino."""
        if not chat_atual or not destino:
            return False
        atual_low = chat_atual.strip().lower()
        dest_low = destino.strip().lower()
        if dest_low in atual_low or atual_low in dest_low:
            return True
        digitos_atual = re.sub(r"\D", "", chat_atual)
        digitos_dest = re.sub(r"\D", "", destino)
        if len(digitos_atual) >= 8 and len(digitos_dest) >= 8:
            return digitos_atual[-8:] == digitos_dest[-8:]
        return False

    def _clicar_e_confirmar_linha_chat(self, alvo_clique, termo_validacao: str) -> bool:
        """Clica no item da lista lateral e só retorna True se o painel #main realmente abrir o destino."""
        try:
            alvo_clique.scroll_into_view_if_needed()
            alvo_clique.click(timeout=5000)
            time.sleep(1.2)
            chat_pos = self._obter_chat_aberto_atual() or ""
            return self._chat_corresponde_destino(chat_pos, termo_validacao)
        except Exception:
            return False

    def _clicar_chat_visivel_na_lista(self, termo: str) -> bool:
        """Procura o chat pelo título principal de cada linha no #pane-side e confirma a abertura no #main."""
        termo_limpo = termo.strip()
        if not termo_limpo:
            return False

        termo_low = termo_limpo.lower()
        digitos_termo = re.sub(r"\D", "", termo_limpo)

        try:
            linhas = self.page.locator(
                "#pane-side div[role='row'], #pane-side div[role='listitem'], "
                "#pane-side div[data-testid='cell-frame-container']"
            )
            qtd_linhas = linhas.count()
            if qtd_linhas > 0:
                indices_exatos = []
                indices_parciais = []
                indices_digitos = []

                for i in range(qtd_linhas):
                    try:
                        linha = linhas.nth(i)
                        # Apenas o PRIMEIRO span[title] / cell-frame-title da linha (título do chat; ignora prévia da última mensagem)
                        titulo_el = linha.locator("[data-testid='cell-frame-title'] span[title], span[title]").first
                        if titulo_el.count() == 0:
                            continue
                        nome = (titulo_el.get_attribute("title") or titulo_el.inner_text() or "").strip()
                        if not nome:
                            continue
                        nome_low = nome.lower()
                        if nome_low == termo_low:
                            indices_exatos.append(i)
                        elif termo_low in nome_low:
                            indices_parciais.append(i)
                        elif len(digitos_termo) >= 8:
                            digitos_nome = re.sub(r"\D", "", nome)
                            if len(digitos_nome) >= 8 and digitos_nome[-8:] == digitos_termo[-8:]:
                                indices_digitos.append(i)
                    except Exception:
                        continue

                for idx in indices_exatos + indices_parciais + indices_digitos:
                    if self._clicar_e_confirmar_linha_chat(linhas.nth(idx), termo_limpo):
                        return True
                return False

            # Fallback caso o DOM do WhatsApp não exponha contêineres de linha padrão
            exato = self.page.locator("#pane-side span[title]").filter(
                has_text=re.compile(rf"^{re.escape(termo_limpo)}$", re.IGNORECASE)
            )
            if exato.count() > 0 and self._clicar_e_confirmar_linha_chat(exato.first, termo_limpo):
                return True

            parcial = self.page.locator("#pane-side span[title]").filter(has_text=termo_limpo)
            if parcial.count() > 0 and self._clicar_e_confirmar_linha_chat(parcial.first, termo_limpo):
                return True

            if len(digitos_termo) >= 8:
                titulos = self.page.locator("#pane-side span[title]")
                for i in range(titulos.count()):
                    el = titulos.nth(i)
                    nome = (el.get_attribute("title") or el.inner_text() or "").strip()
                    digitos_nome = re.sub(r"\D", "", nome)
                    if len(digitos_nome) >= 8 and digitos_nome[-8:] == digitos_termo[-8:]:
                        if self._clicar_e_confirmar_linha_chat(el, termo_limpo):
                            return True
        except Exception as e:
            print(f"[WhatsApp] Aviso ao clicar no chat '{termo_limpo}' na lista lateral: {e}")
        return False

    def _rolar_lista_chats_topo(self) -> None:
        """Garante que a barra lateral (#pane-side) esteja no topo antes de procurar um chat."""
        try:
            self.page.evaluate("""() => {
                const pane = document.querySelector('#pane-side');
                if (pane) pane.scrollTop = 0;
            }""")
            time.sleep(0.25)
        except Exception:
            pass

    def _clicar_resultado_busca_por_digitos(self, digitos_termo: str) -> bool:
        """Clica em uma linha de resultado cujo título principal contenha os últimos 8 dígitos e confirma troca no #main."""
        if len(digitos_termo) < 8:
            return False
        ultimos8 = digitos_termo[-8:]
        ultimos8_hifen = f"{ultimos8[:4]}-{ultimos8[4:]}"
        try:
            linhas = self.page.locator(
                "#pane-side div[role='row'], #pane-side div[role='listitem'], "
                "#pane-side div[data-testid='cell-frame-container']"
            )
            for idx in range(min(linhas.count(), 12)):
                linha = linhas.nth(idx)
                try:
                    # Verifica apenas o primeiro título da linha (nunca remetente/prévia da última mensagem)
                    cabecalho = linha.evaluate("""el => {
                        const t = el.querySelector('[data-testid=\"cell-frame-title\"] span[title], span[title], [data-testid=\"cell-frame-title\"]');
                        return t ? (t.getAttribute('title') || t.textContent || '') : '';
                    }""") or ""
                    cab_digits = re.sub(r"\D", "", cabecalho)
                    if (
                        ultimos8 in cabecalho
                        or ultimos8_hifen in cabecalho
                        or (len(cab_digits) >= 8 and cab_digits[-8:] == ultimos8)
                    ):
                        if self._clicar_e_confirmar_linha_chat(linha, digitos_termo):
                            return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    def _abrir_chat_via_url_telefone(self, digitos: str) -> bool:
        """Fallback direto via web.whatsapp.com/send?phone=... quando o chat não aparece na busca."""
        if len(digitos) < 8:
            return False
        candidatos = [digitos]
        # Se tiver formato BR com DDI 55 + DDD + 9 + 8 dígitos (13 dígitos), inclui também variante sem o 9º dígito
        if len(digitos) == 13 and digitos.startswith("55") and digitos[4] == "9":
            candidatos.append(digitos[:4] + digitos[5:])

        for numero in candidatos:
            try:
                url = f"https://web.whatsapp.com/send?phone={numero}"
                self.page.goto(url, wait_until="load", timeout=45000)
                seletor_pronto = "#main footer div[contenteditable='true'], div[data-testid='popup-controls-ok']"
                self.page.wait_for_selector(seletor_pronto, timeout=20000)

                btn_ok_invalido = self.page.locator("div[data-testid='popup-controls-ok'], button:has-text('OK')")
                if btn_ok_invalido.count() > 0 and btn_ok_invalido.first.is_visible():
                    try:
                        btn_ok_invalido.first.click(timeout=2000)
                    except Exception:
                        pass
                    continue

                if self.page.locator("#main footer div[contenteditable='true']").count() > 0:
                    time.sleep(0.8)
                    return True
            except Exception as e:
                print(f"[WhatsApp] Aviso ao abrir chat direto para {numero}: {e}")
        return False

    def _abrir_chat_por_nome_ou_numero(self, termo: str, permitir_url_direta: bool = False) -> bool:
        """Abre um chat clicando direto na lista lateral, buscando (com variações de telefone) ou via link direto."""
        if not termo or not termo.strip():
            return False

        termo_limpo = termo.strip()
        chat_inicial = self._obter_chat_aberto_atual() or ""
        self._rolar_lista_chats_topo()
        if self._clicar_chat_visivel_na_lista(termo_limpo):
            return True

        digitos = re.sub(r"\D", "", termo_limpo)
        consultas_busca = [termo_limpo]
        if len(digitos) >= 8:
            ultimos8 = digitos[-8:]
            ultimos8_hifen = f"{ultimos8[:4]}-{ultimos8[4:]}"
            for q in (ultimos8, ultimos8_hifen):
                if q not in consultas_busca:
                    consultas_busca.append(q)

        campo_busca = self.page.locator(
            "#side div[contenteditable='true'][role='textbox'], "
            "#side div[contenteditable='true'][data-tab='3'], "
            "div[contenteditable='true'][data-tab='3'], "
            "div[aria-label*='Caixa de texto de pesquisa'], "
            "div[aria-label='Pesquisar texto da caixa']"
        )
        if campo_busca.count() > 0:
            try:
                for consulta in consultas_busca:
                    campo_busca.first.click(timeout=5000)
                    self.page.keyboard.press("ControlOrMeta+a")
                    self.page.keyboard.press("Backspace")
                    campo_busca.first.press_sequentially(consulta, delay=30)
                    time.sleep(1.5)

                    if self._clicar_chat_visivel_na_lista(termo_limpo):
                        return True
                    if len(digitos) >= 8 and self._clicar_resultado_busca_por_digitos(digitos):
                        return True

                    self.page.keyboard.press("Enter")
                    time.sleep(1.2)
                    chat_pos = self._obter_chat_aberto_atual() or ""
                    if self._chat_corresponde_destino(chat_pos, termo_limpo):
                        return True
            except Exception as e:
                print(f"[WhatsApp] Aviso ao buscar chat '{termo_limpo}': {e}")
            finally:
                self._limpar_busca_whatsapp()

        if permitir_url_direta and len(digitos) >= 8:
            print(f"[WhatsApp] Tentando abertura direta do contato '{termo_limpo}'...")
            if self._abrir_chat_via_url_telefone(digitos):
                return True

        return False

    def selecionar_chat_alvo(self, nome_chat: Optional[str] = None) -> str:
        """
        Seleciona o chat desejado pelo nome ou abre automaticamente
        a conversa mais recente (não ignorada) caso nenhuma esteja aberta.
        """
        self._fechar_modais_whatsapp()
        chat_a_buscar = (nome_chat if nome_chat is not None else self.chat_alvo or "").strip()

        if chat_a_buscar:
            chat_aberto = self._obter_chat_aberto_atual() or ""
            if self._chat_corresponde_destino(chat_aberto, chat_a_buscar):
                return chat_aberto

            print(f"[WhatsApp] Buscando pelo chat específico: '{chat_a_buscar}'...")
            self._abrir_chat_por_nome_ou_numero(chat_a_buscar)
        else:
            # Se não há chat fixo, verifica se há conversa aberta no painel principal (#main)
            painel_principal = self.page.locator("#main")
            if painel_principal.count() == 0:
                print("[WhatsApp] Nenhuma conversa aberta na tela. Abrindo o primeiro chat válido da lista lateral...")
                chats_laterais = self.page.locator(
                    "#pane-side div[role='row'], #pane-side div[role='listitem'], "
                    "#pane-side div[data-testid='cell-frame-container']"
                )
                clicou = False
                for idx in range(min(chats_laterais.count(), 15)):
                    try:
                        linha = chats_laterais.nth(idx)
                        titulo_el = linha.locator("span[title]").first
                        nome_linha = titulo_el.get_attribute("title") or titulo_el.inner_text().strip() if titulo_el.count() > 0 else ""
                        if nome_linha and self._chat_esta_ignorado(nome_linha):
                            continue
                        linha.click(timeout=5000)
                        time.sleep(1.5)
                        clicou = True
                        break
                    except Exception:
                        continue

                if not clicou:
                    try:
                        titulos = self.page.locator("#pane-side span[title]")
                        for idx in range(min(titulos.count(), 15)):
                            nome_t = titulos.nth(idx).get_attribute("title") or titulos.nth(idx).inner_text().strip()
                            if nome_t and self._chat_esta_ignorado(nome_t):
                                continue
                            titulos.nth(idx).click(timeout=5000)
                            time.sleep(1.5)
                            break
                    except Exception as e:
                        print(f"[WhatsApp] Aviso ao abrir primeiro chat da lista: {e}")

        header_title = self.page.locator(
            "#main header span[title], #main header div[role='button'] span[dir='auto'], #main header span[dir='auto'], header span[title]"
        )
        nome_contato = "Chat_Ativo"
        if header_title.count() > 0:
            texto = header_title.first.inner_text().strip()
            if texto:
                nome_contato = texto

        print(f"[WhatsApp] Conversa ativa: {nome_contato}")
        return nome_contato

    def _carregar_dados_checkpoint(self) -> Optional[Dict[str, Any]]:
        if CHECKPOINT_FILE.exists():
            try:
                with open(CHECKPOINT_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return None
        return None

    def _salvar_dados_checkpoint(self, dados: Dict[str, Any]) -> None:
        try:
            escrever_json_atomico(CHECKPOINT_FILE, dados)
        except Exception as e:
            print(f"[WhatsApp] Aviso ao salvar checkpoint: {e}")

    def _gerar_id_mensagem(self, elemento) -> str:
        try:
            data_id = elemento.evaluate(
                "el => el.getAttribute('data-id') || (el.closest('[data-id]') ? el.closest('[data-id]').getAttribute('data-id') : '')"
            )
            if data_id:
                return data_id
        except Exception:
            data_id = elemento.get_attribute("data-id")
            if data_id:
                return data_id

        pre_text = elemento.get_attribute("data-pre-plain-text") or ""
        texto = elemento.inner_text().strip()
        return f"{pre_text}_{texto}"

    def _extrair_data_hora_mensagem(self, pre_text: str) -> Optional[datetime]:
        """Extrai o timestamp (precisão de minuto) do atributo data-pre-plain-text do WhatsApp."""
        if not pre_text:
            return None
        # Padrão PT-BR: [08:35, 26/11/2026]
        m_pt = re.search(r"\[(\d{1,2}:\d{2}),\s*(\d{2}/\d{2}/\d{4})\]", pre_text)
        if m_pt:
            try:
                return datetime.strptime(f"{m_pt.group(2)} {m_pt.group(1)}", "%d/%m/%Y %H:%M")
            except ValueError:
                pass
        # Padrão EN fallback: [8:35 AM, 11/26/2026]
        m_en = re.search(r"\[(\d{1,2}:\d{2}\s*[AP]M),\s*(\d{1,2}/\d{1,2}/\d{4})\]", pre_text, re.IGNORECASE)
        if m_en:
            try:
                return datetime.strptime(f"{m_en.group(2)} {m_en.group(1).upper()}", "%m/%d/%Y %I:%M %p")
            except ValueError:
                pass
        return None

    def _eh_mensagem_alerta_bot(self, texto: str) -> bool:
        """Identifica mensagens de alerta enviadas pelo próprio robô para evitar loop."""
        texto_low = (texto or "").lower()
        assinaturas_alerta = (
            "alerta nota inexistente",
            "alerta lançador de notas",
            "alerta boleto divergente",
            "alerta de boleto divergente",
            "alerta de erro no lançamento",
            "relatório horário",
            "relatorio horario",
            "possui itens sem cadastro no sistema",
            "ainda não chegou no sistema",
            "ainda nao chegou no sistema",
            "já foi lançada antes no sistema",
            "ja foi lancada antes no sistema",
            "teve os itens cadastrados e foi lançada",
            "teve os itens cadastrados e foi lancada",
            "que aguardava cadastro de itens, já foi lançada",
            "que aguardava cadastro de itens, ja foi lancada",
            "alerta medicamento controlado",
            "medicamento controlado/antimicrobiano",
            "contém medicamento controlado",
            "contem medicamento controlado",
            "precisa ser lançada manualmente",
            "precisa ser lancada manualmente",
            "aguardava lançamento manual",
            "aguardava lancamento manual",
            "medicamento controlado) já foi lançada",
            "medicamento controlado) ja foi lancada",
            "já chegou e foi lançada no sistema",
            "ja chegou e foi lancada no sistema",
            "que antes não constava no sistema",
            "que antes nao constava no sistema",
            "que havia dado erro",
            "havia dado erro no lançamento",
            "havia dado erro no lancamento",
            "já foi lançada no sistema",
            "ja foi lancada no sistema",
            "a nota ainda não chegou",
            "a nota ainda nao chegou",
            "cadastro de itens",
            "calma! a *nf",
            "calma! a nf",
            "aguardando cadastro de produto no sistema",
            "aguardando lançamento manual)",
            "aguardando lancamento manual)",
            "ainda não apareceu no sistema",
            "ainda nao apareceu no sistema",
            "pendência no lançamento",
            "pendencia no lancamento",
            "já está na fila e está sendo processada",
            "ja esta na fila e esta sendo processada",
            "nova tentativa automática em instantes",
            "nova tentativa automatica em instantes",
            "já está sendo conferida no sistema",
            "ja esta sendo conferida no sistema",
        )
        if any(assinatura in texto_low for assinatura in assinaturas_alerta):
            return True

        # Ignora também qualquer aviso programado configurado pelo usuário (mesmo após WhatsApp remover * / emojis)
        avisos = getattr(self, "avisos_grupo", None) or []
        if avisos:
            norm_balao = normalizar_texto_comparacao(texto)
            if norm_balao:
                palavras_balao = set(norm_balao.split())
                for aviso in avisos:
                    raw_aviso = aviso.get("texto", "") if isinstance(aviso, dict) else str(aviso)
                    norm_aviso = normalizar_texto_comparacao(raw_aviso)
                    if not norm_aviso:
                        continue
                    if norm_aviso in norm_balao or norm_balao == norm_aviso:
                        return True
                    palavras_aviso = norm_aviso.split()
                    if len(palavras_aviso) >= 4:
                        comuns = sum(1 for p in palavras_aviso if p in palavras_balao)
                        if (comuns / len(palavras_aviso)) >= 0.8:
                            return True
        return False

    @staticmethod
    def _eh_balao_saida_propria(elemento, pre_text: str = "") -> bool:
        """Identifica se o balão foi enviado pela própria conta do robô (message-out / true_ / Você)."""
        if pre_text and re.search(r"\]\s*voc[eê]\s*:", pre_text, re.IGNORECASE):
            return True
        try:
            eh_out = elemento.evaluate(
                """el => {
                    if (el.classList && el.classList.contains('message-out')) return true;
                    if (el.closest('.message-out')) return true;
                    const row = el.closest('[data-id]') || el;
                    const dataId = (row.getAttribute && row.getAttribute('data-id')) || '';
                    if (dataId.startsWith('true_')) return true;
                    return Boolean(row.querySelector("[data-icon='msg-check'], [data-icon='msg-dblcheck'], [data-icon='msg-time']"));
                }"""
            )
            return isinstance(eh_out, bool) and eh_out
        except Exception:
            return False

    def _extrair_notas_do_chat_aberto(self, nome_contato: str, checkpoint: Dict[str, Any]) -> Tuple[List[str], List[str]]:
        """Lê os balões da conversa atualmente aberta no #main e enfileira novas notas."""
        if self._chat_esta_ignorado(nome_contato):
            print(f"[WhatsApp] 🚫 Chat '{nome_contato}' está na lista de ignorados. Pulando...")
            return [], []

        time.sleep(1)
        # Usa preferencialmente div[data-pre-plain-text] para evitar ler o mesmo balão 2 vezes
        locators_mensagens = self.page.locator("#main div[data-pre-plain-text]")
        if locators_mensagens.count() == 0:
            locators_mensagens = self.page.locator("#main div.message-in, #main div.message-out")
        total_elementos = locators_mensagens.count()

        if total_elementos == 0:
            print(f"[WhatsApp] Nenhuma mensagem encontrada no painel da conversa '{nome_contato}'.")
            return [], []

        print(f"[WhatsApp] Lendo mensagens de '{nome_contato}' ({total_elementos} balões detectados)...")
        ids_processados_set = set(checkpoint.get("ids_processados", []))
        marco_zero_minuto: Optional[datetime] = None
        if checkpoint.get("criado_em"):
            try:
                marco_zero_minuto = datetime.fromtimestamp(float(checkpoint["criado_em"])).replace(second=0, microsecond=0)
            except Exception:
                marco_zero_minuto = None

        novas_notas: List[str] = []
        novos_ids: List[str] = []
        reenvios_para_avisar: List[Tuple[str, str, str]] = []

        # Lê as últimas 30 mensagens para performance e precisão
        inicio = max(0, total_elementos - 30)
        for i in range(inicio, total_elementos):
            try:
                elemento = locators_mensagens.nth(i)
                pre_text = elemento.get_attribute("data-pre-plain-text") or ""

                # Ignora qualquer mensagem com horário estritamente anterior ao marco zero (mesmo se rolar o histórico)
                if marco_zero_minuto and pre_text:
                    msg_dt = self._extrair_data_hora_mensagem(pre_text)
                    if msg_dt and msg_dt < marco_zero_minuto:
                        continue

                msg_id = self._gerar_id_mensagem(elemento)

                if msg_id in ids_processados_set or msg_id in novos_ids:
                    continue

                # Checa primeiro o texto completo do balão para ignorar qualquer alerta/resposta do próprio robô
                # (mesmo quando a resposta estiver citando o número original da nota no topo do balão)
                try:
                    texto_completo_balao = elemento.inner_text().strip()
                except Exception:
                    texto_completo_balao = ""

                if texto_completo_balao and self._eh_mensagem_alerta_bot(texto_completo_balao):
                    novos_ids.append(msg_id)
                    continue

                # Extrai apenas o texto real enviado (evitando ler a citação no topo do balão)
                try:
                    texto = elemento.evaluate("""el => {
                        const spans = Array.from(el.querySelectorAll('span.selectable-text, span.copyable-text'));
                        const semCitacao = spans.filter(s => !s.closest("[data-testid='quoted-message'], [aria-label*='Mensagem citada']"));
                        if (semCitacao.length > 0) {
                            return semCitacao.map(s => s.innerText).join('\\n').trim();
                        }
                        if (spans.length > 0) return spans[spans.length - 1].innerText.trim();
                        const ltr = el.querySelectorAll("span[dir='ltr']");
                        if (ltr.length > 0) return ltr[ltr.length - 1].innerText.trim();
                        return (el.innerText || '').trim();
                    }""")
                except Exception:
                    texto_elem = elemento.locator("span.selectable-text, span.copyable-text, span[dir='ltr']")
                    if texto_elem.count() > 0:
                        texto = texto_elem.last.inner_text().strip()
                    else:
                        texto = texto_completo_balao

                if not texto:
                    continue

                novos_ids.append(msg_id)

                if self._eh_mensagem_alerta_bot(texto):
                    continue

                # Se for mensagem enviada pela própria conta do robô com texto descritivo, ignora
                # (preserva envio manual caso alguém digite apenas dígitos de NF no aparelho do robô)
                if self._eh_balao_saida_propria(elemento, pre_text) and re.search(r"[A-Za-zÀ-ÿ]", texto):
                    continue

                # Identifica se há remetente específico gravado no atributo data-pre-plain-text
                origem_especifica = nome_contato
                if pre_text:
                    match_remetente = re.search(r"\]\s*([^:]+):", pre_text)
                    if match_remetente:
                        nome_remetente = match_remetente.group(1).strip()
                        if nome_remetente and nome_remetente.lower() != "você":
                            origem_especifica = nome_remetente

                numeros = extrair_numeros_notas(texto)
                if numeros:
                    print(f"  [WhatsApp] Mensagem identificada de '{origem_especifica}': '{texto}' -> Notas: {numeros}")
                    for num in numeros:
                        foi_inserida = inserir_nota(
                            numero_nota=num,
                            origem_contato=origem_especifica,
                            chat_origem=nome_contato,
                        )
                        if foi_inserida:
                            print(f"  -> [NOVA NOTA CAPTURADA] Nº {num} ({origem_especifica}) enfileirada no banco local.")
                            novas_notas.append(num)
                        else:
                            status_atual = obter_status_nota(origem_especifica, num)
                            if status_atual in ("lancado", "duplicada_erp"):
                                status_ant = agendar_verificacao_duplicidade(
                                    origem_especifica, num, chat_origem=nome_contato
                                )
                                if status_ant:
                                    print(f"  -> [REENVIO DETECTADO] Nº {num} ({origem_especifica}) estava como '{status_ant}'; agendada conferência real no ERP.")
                                else:
                                    msg_dup = "Nota já lançada anteriormente (reenviada no WhatsApp)"
                                    registrar_duplicidade(num, origem_especifica, msg_dup)
                                    print(f"  -> [DUPLICIDADE] Nº {num} ({origem_especifica}) já lançada antes. Registrada em duplicidades.csv.")
                            else:
                                print(f"  -> [INFO] Nº {num} ({origem_especifica}) já estava no banco de dados (status: {status_atual}).")
                                msg_calma = obter_mensagem_reenvio_pendente(status_atual, num)
                                if msg_calma:
                                    reenvios_para_avisar.append((num, origem_especifica, msg_calma))

            except Exception as err:
                continue

        for num_av, orig_av, msg_av in reenvios_para_avisar:
            respondeu = False
            try:
                respondeu = bool(
                    self.responder_mensagem_nota(
                        num_av,
                        msg_av,
                        origem_contato=orig_av,
                        mensagem_fallback=msg_av,
                        max_rolagens=0,
                    )
                )
            except Exception as err_av:
                print(f"  [WhatsApp] Aviso ao responder reenvio da NF {num_av}: {err_av}")
            if not respondeu:
                enfileirar_pendencia_whatsapp(
                    "resposta",
                    nome_contato,
                    numero_nota=num_av,
                    mensagem=msg_av,
                    mensagem_fallback=msg_av,
                )

        return novas_notas, novos_ids

    def _obter_chat_aberto_atual(self) -> Optional[str]:
        """Retorna o nome do chat atualmente aberto no painel #main, ou None se não houver nenhum."""
        try:
            if self.page.locator("#main").count() == 0:
                return None
            header_title = self.page.locator(
                "#main header span[title], #main header div[role='button'] span[dir='auto'], #main header span[dir='auto']"
            )
            if header_title.count() > 0:
                texto = header_title.first.inner_text().strip()
                if texto:
                    return texto
            return "Chat_Ativo"
        except Exception:
            return None

    def _detectar_banner_sem_conexao(self) -> bool:
        """Detecta avisos de queda de conexão/aparelho no topo da barra lateral (fora das mensagens)."""
        try:
            return bool(self.page.evaluate("""() => {
                const icones = document.querySelectorAll(
                    "[data-testid='alert-phone-connection'], [data-testid='alert-computer-connection'], " +
                    "[data-icon='alert-phone'], [data-icon='alert-computer']"
                );
                for (const el of icones) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) return true;
                }
                const side = document.querySelector('#side');
                if (!side) return false;
                const pane = document.querySelector('#pane-side');
                const topLimite = pane ? pane.getBoundingClientRect().top : 9999;
                for (const el of side.querySelectorAll('div, span')) {
                    const r = el.getBoundingClientRect();
                    if (r.height <= 0 || r.top >= topLimite) continue;
                    const txt = (el.innerText || '').toLowerCase();
                    if (
                        txt.includes('computador sem conex') ||
                        txt.includes('telefone desconectado') ||
                        txt.includes('tentando conectar') ||
                        txt.includes('phone not connected') ||
                        txt.includes('computer not connected') ||
                        txt.includes('trying to reach phone')
                    ) {
                        return true;
                    }
                }
                return false;
            }"""))
        except Exception:
            return False

    def _garantir_sessao_ativa(self) -> bool:
        """Verifica se o WhatsApp Web continua conectado (ou se caiu/pediu QR Code) e tenta recuperar."""
        try:
            if not self.page or self.page.is_closed():
                print("[WhatsApp - Auto-Recuperação] 🔄 Janela do WhatsApp fechada detectada! Reabrindo...")
                self.status_conexao = "sem_conexao"
                self.iniciar()
                return self.abrir_e_garantir_login()

            if self.page.locator("canvas[aria-label='Scan me!'], div[data-ref]").count() > 0:
                self.status_conexao = "qr_code"
                self._ciclos_sem_conexao = 0
                print("[WhatsApp - Alerta] ⚠️ Sessão desconectada (QR Code necessário)! Escaneie novamente para retomar a leitura.")
                return False

            if self.page.locator("#pane-side, div[aria-label='Lista de conversas'], #main").count() > 0:
                if self._detectar_banner_sem_conexao():
                    self.status_conexao = "sem_conexao"
                    self._ciclos_sem_conexao += 1
                    print(f"[WhatsApp - Alerta] ⚠️ WhatsApp sem conexão ({self._ciclos_sem_conexao}/3 ciclos consecutivos).")
                    if self._ciclos_sem_conexao >= 3:
                        print("[WhatsApp - Auto-Recuperação] 🔄 Sem conexão persistente por 3 ciclos; recarregando WhatsApp Web...")
                        self._ciclos_sem_conexao = 0
                        self.page.reload(wait_until="load", timeout=30000)
                        return self.abrir_e_garantir_login(timeout_login=30)
                    return True

                self.status_conexao = "conectado"
                self._ciclos_sem_conexao = 0
                return True

            self.status_conexao = "sem_conexao"
            print("[WhatsApp - Auto-Recuperação] 🔄 Lista de conversas ausente; recarregando WhatsApp Web...")
            self.page.reload(wait_until="load", timeout=30000)
            return self.abrir_e_garantir_login(timeout_login=45)
        except Exception as err:
            self.status_conexao = "sem_conexao"
            print(f"[WhatsApp - Auto-Recuperação] Falha ao validar sessão: {err}")
            registrar_excecao_log("WhatsApp sessao", err)
            salvar_screenshot_diagnostico(
                self.page,
                "zap_sessao_erro",
                diretorio=ERROS_PRINTS_DIR,
                rotulo_log="WhatsApp",
            )
            try:
                self.iniciar()
                return self.abrir_e_garantir_login(timeout_login=45)
            except Exception as err_rec:
                registrar_excecao_log("WhatsApp reabrir sessao", err_rec)
                return False

    def ler_mensagens_e_enfileirar(self) -> Tuple[int, List[str]]:
        """
        Varre TODAS as conversas com mensagens novas/não lidas (Multi-Lojas).
        Se várias lojas enviarem mensagens simultaneamente, abre cada uma
        e enfileira todas as notas no SQLite.
        """
        if not self._garantir_sessao_ativa():
            return 0, []

        self._fechar_abas_extras()
        self._ciclo_varredura += 1

        self._fechar_modais_whatsapp()
        checkpoint = self._carregar_dados_checkpoint()
        alvo_fixo = (self.chat_alvo or "").strip()

        # 1. Se for a primeira execução (ou após zerar checkpoint), define o marco zero em 100% das mensagens atuais
        if not checkpoint:
            nome_contato = self.selecionar_chat_alvo(alvo_fixo if alvo_fixo else None)
            locators = self.page.locator("#main div[data-pre-plain-text]")
            if locators.count() == 0:
                locators = self.page.locator("#main div.message-in, #main div.message-out")
            total_locs = locators.count()
            ids_iniciais = []
            for i in range(total_locs):
                ids_iniciais.append(self._gerar_id_mensagem(locators.nth(i)))

            # Salva TODAS as mensagens visíveis atualmente para não ler notas antigas após zerar checkpoint
            ids_historico = ids_iniciais
            ultimo_id = ids_iniciais[-1] if ids_iniciais else ""

            checkpoint = {
                "criado_em": time.time(),
                "ultimo_id_processado": ultimo_id,
                "ids_processados": ids_historico[-1500:],
            }
            self._salvar_dados_checkpoint(checkpoint)
            print("[WhatsApp] 🚀 Marco zero definido! Mensagens anteriores ignoradas; monitorando apenas novas mensagens.")

        todas_novas_notas: List[str] = []
        todos_novos_ids: List[str] = []

        # 2. Se houver um Grupo Exclusivo (chat alvo fixo), foca exclusivamente nele
        if alvo_fixo:
            nome_contato = self.selecionar_chat_alvo(alvo_fixo)
            novas, ids = self._extrair_notas_do_chat_aberto(nome_contato, checkpoint)
            todas_novas_notas.extend(novas)
            todos_novos_ids.extend(ids)
        else:
            # 3. VARREDURA MULTI-LOJAS: lê SEMPRE o chat já aberto na tela + todas as conversas não lidas válidas
            chats_lidos_no_ciclo = set()

            # 3A. Se já houver uma conversa aberta na tela (#main), lê ela imediatamente
            chat_aberto = self._obter_chat_aberto_atual()
            if chat_aberto:
                if self._chat_esta_ignorado(chat_aberto):
                    print(f"[WhatsApp] 🚫 Chat aberto '{chat_aberto}' está na lista de ignorados. Pulando...")
                else:
                    novas, ids = self._extrair_notas_do_chat_aberto(chat_aberto, checkpoint)
                    todas_novas_notas.extend(novas)
                    todos_novos_ids.extend(ids)
                    chats_lidos_no_ciclo.add(chat_aberto.lower())

            # 3B. Detecta outras conversas com selo de mensagem não lida
            seletor_badges_nao_lidos = (
                "#pane-side span[aria-label*='não lida'], "
                "#pane-side span[aria-label*='não lidas'], "
                "#pane-side span[aria-label*='unread'], "
                "#pane-side span[aria-label*='Unread'], "
                "#pane-side span[data-testid='icon-unread-count'], "
                "#pane-side span[data-icon='unread-count'], "
                "#pane-side [data-testid='unread-count']"
            )

            badges_nao_lidos = self.page.locator(seletor_badges_nao_lidos)
            total_badges = badges_nao_lidos.count()

            if total_badges > 0:
                # Lê os títulos dos chats não lidos na barra lateral antes de clicar (para não abrir chats ignorados)
                nomes_nao_lidos: List[str] = []
                try:
                    nomes_nao_lidos = self.page.evaluate("""() => {
                        const badges = document.querySelectorAll(
                            "#pane-side span[aria-label*='não lida'], #pane-side span[aria-label*='não lidas'], " +
                            "#pane-side span[aria-label*='unread'], #pane-side span[aria-label*='Unread'], " +
                            "#pane-side span[data-testid='icon-unread-count'], #pane-side span[data-icon='unread-count'], " +
                            "#pane-side [data-testid='unread-count']"
                        );
                        const nomes = [];
                        for (const b of badges) {
                            const row = b.closest("div[role='row'], div[role='listitem'], div[data-testid='cell-frame-container'], div[tabindex='-1']");
                            if (row) {
                                const titleEl = row.querySelector("span[title]");
                                const nome = titleEl ? (titleEl.getAttribute("title") || titleEl.textContent || "").trim() : "";
                                if (nome && !nomes.includes(nome)) {
                                    nomes.push(nome);
                                }
                            }
                        }
                        return nomes;
                    }""")
                except Exception:
                    nomes_nao_lidos = []

                if nomes_nao_lidos:
                    for nome_loja in nomes_nao_lidos[:15]:
                        try:
                            if self._chat_esta_ignorado(nome_loja):
                                print(f"[WhatsApp] 🚫 Grupo/Chat '{nome_loja}' ignorado conforme filtro (sem abrir).")
                                continue

                            if nome_loja.lower() in chats_lidos_no_ciclo:
                                continue

                            chat_row = self.page.locator("#pane-side span[title]").filter(has_text=nome_loja).first
                            if chat_row.count() == 0:
                                continue

                            chat_row.click()
                            time.sleep(1.2)

                            print(f"[WhatsApp Multi-Lojas] Abrindo conversa de: {nome_loja}...")
                            novas, ids = self._extrair_notas_do_chat_aberto(nome_loja, checkpoint)
                            todas_novas_notas.extend(novas)
                            todos_novos_ids.extend(ids)
                            chats_lidos_no_ciclo.add(nome_loja.lower())
                        except Exception as err_chat:
                            print(f"[WhatsApp] Aviso ao processar conversa '{nome_loja}': {err_chat}")
                            continue
                else:
                    # Fallback caso o DOM da barra lateral não exponha span[title]
                    chats_a_processar = min(total_badges, 15)
                    for _ in range(chats_a_processar):
                        try:
                            badges_atual = self.page.locator(seletor_badges_nao_lidos)
                            if badges_atual.count() == 0:
                                break

                            badge_alvo = badges_atual.first
                            badge_alvo.click()
                            time.sleep(1.2)

                            nome_loja = self._obter_chat_aberto_atual() or "Loja_WhatsApp"

                            if self._chat_esta_ignorado(nome_loja):
                                print(f"[WhatsApp] 🚫 Chat '{nome_loja}' está na lista de ignorados. Pulando...")
                                continue

                            if nome_loja.lower() in chats_lidos_no_ciclo:
                                continue

                            print(f"[WhatsApp Multi-Lojas] Abrindo conversa de: {nome_loja}...")
                            novas, ids = self._extrair_notas_do_chat_aberto(nome_loja, checkpoint)
                            todas_novas_notas.extend(novas)
                            todos_novos_ids.extend(ids)
                            chats_lidos_no_ciclo.add(nome_loja.lower())

                        except Exception as err_chat:
                            print(f"[WhatsApp] Aviso ao processar conversa não lida: {err_chat}")
                            continue

            # 3C. Varredura periódica de redundância nos 5 chats mais recentes do topo (a cada 3 ciclos)
            # Garante leitura mesmo se alguém abrir a mensagem no celular e apagar a bolinha verde.
            if self._ciclo_varredura % 3 == 0:
                try:
                    top_chats: List[str] = self.page.evaluate("""() => {
                        const rows = Array.from(document.querySelectorAll("#pane-side div[role='row'], #pane-side div[role='listitem'], #pane-side div[data-testid='cell-frame-container']"));
                        const comPos = rows.map(r => {
                            const rect = r.getBoundingClientRect();
                            const t = r.querySelector("span[title]");
                            const nome = t ? (t.getAttribute("title") || t.textContent || "").trim() : "";
                            return { nome, top: rect.top, height: rect.height };
                        }).filter(x => x.nome && x.height > 0 && x.top >= 0);
                        comPos.sort((a, b) => a.top - b.top);
                        const unicos = [];
                        for (const item of comPos) {
                            if (!unicos.includes(item.nome)) unicos.push(item.nome);
                            if (unicos.length >= 5) break;
                        }
                        return unicos;
                    }""")
                except Exception:
                    top_chats = []

                for nome_top in top_chats:
                    try:
                        if self._chat_esta_ignorado(nome_top) or nome_top.lower() in chats_lidos_no_ciclo:
                            continue
                        if self._clicar_chat_visivel_na_lista(nome_top):
                            novas, ids = self._extrair_notas_do_chat_aberto(nome_top, checkpoint)
                            todas_novas_notas.extend(novas)
                            todos_novos_ids.extend(ids)
                            chats_lidos_no_ciclo.add(nome_top.lower())
                    except Exception:
                        continue

            # 3D. Se nenhum chat válido estava aberto e nenhum badge válido foi lido, abre o primeiro chat válido
            if not chats_lidos_no_ciclo and not chat_aberto:
                nome_contato = self.selecionar_chat_alvo()
                novas, ids = self._extrair_notas_do_chat_aberto(nome_contato, checkpoint)
                todas_novas_notas.extend(novas)
                todos_novos_ids.extend(ids)

        # 4. Atualiza o checkpoint no arquivo JSON
        if todos_novos_ids:
            lista_atual = checkpoint.get("ids_processados", [])
            lista_atual.extend(todos_novos_ids)
            checkpoint["ids_processados"] = lista_atual[-1500:]
            checkpoint["ultimo_id_processado"] = todos_novos_ids[-1]
            checkpoint["atualizado_em"] = time.time()
            self._salvar_dados_checkpoint(checkpoint)
            print(f"[WhatsApp] Varredura concluída: {len(todas_novas_notas)} nova(s) nota(s) enfileirada(s).")
        else:
            print("[WhatsApp] Nenhuma nota nova recebida desde a última verificação.")

        return len(todas_novas_notas), todas_novas_notas

    def _rolar_chat_para_baixo(self) -> None:
        """Mantém o painel #main rolado para as mensagens mais recentes."""
        try:
            self.page.evaluate("""() => {
                const app = document.querySelector('#main [role="application"]');
                const scrollArea = app ? app.parentElement : document.querySelector('#main div.copyable-area');
                if (scrollArea) scrollArea.scrollTop = scrollArea.scrollHeight;
            }""")
        except Exception:
            pass

    def _rolar_chat_para_cima(self) -> bool:
        """Rola o painel #main uma tela para cima para carregar mensagens anteriores."""
        try:
            return bool(self.page.evaluate("""() => {
                const app = document.querySelector('#main [role="application"]');
                const scrollArea = app ? app.parentElement : document.querySelector('#main div.copyable-area');
                if (!scrollArea || scrollArea.scrollTop <= 0) return false;
                const passo = Math.max(400, (scrollArea.clientHeight || 600) * 0.85);
                scrollArea.scrollTop = Math.max(0, scrollArea.scrollTop - passo);
                return true;
            }"""))
        except Exception:
            return False

    def _localizar_balao_nota(
        self,
        numero_nota: str,
        origem_contato: Optional[str] = None,
        max_rolagens: int = 0,
    ):
        """
        Abre a conversa de origem (se necessário) e retorna o balão mais recente da NF
        enviado pela loja/usuário, ignorando mensagens enviadas pelo próprio robô.
        Se max_rolagens > 0 e não estiver visível na tela atual, rola para cima tentando localizar.
        """
        alvo_fixo = (self.chat_alvo or "").strip()
        destino_chat = alvo_fixo if alvo_fixo else origem_contato
        if destino_chat and destino_chat not in ("Chat_Ativo", "Loja_WhatsApp"):
            chat_atual = self._obter_chat_aberto_atual() or ""
            if not self._chat_corresponde_destino(chat_atual, destino_chat):
                self.selecionar_chat_alvo(destino_chat)
                time.sleep(1)

        num_limpo = str(numero_nota).strip()
        num_sem_zero = num_limpo.lstrip("0") or num_limpo
        candidatos_num = [num_limpo] if num_sem_zero == num_limpo else [num_limpo, num_sem_zero]

        def _buscar_visivel():
            for termo_nf in candidatos_num:
                bolhas = self.page.locator(
                    f"#main div[data-id]:has-text('{termo_nf}'), "
                    f"#main div.message-in:has-text('{termo_nf}'), "
                    f"#main div.message-out:has-text('{termo_nf}')"
                )
                total = bolhas.count()
                for idx in range(total - 1, -1, -1):
                    cand = bolhas.nth(idx)
                    try:
                        txt = cand.inner_text()
                    except Exception:
                        txt = ""
                    if txt and (
                        self._eh_mensagem_alerta_bot(txt)
                        or (self._eh_balao_saida_propria(cand) and re.search(r"[A-Za-zÀ-ÿ]", txt))
                    ):
                        continue
                    return cand
            return None

        encontrado = _buscar_visivel()
        if encontrado is not None or max_rolagens <= 0:
            return encontrado

        for _ in range(max_rolagens):
            if not self._rolar_chat_para_cima():
                break
            time.sleep(0.8)
            encontrado = _buscar_visivel()
            if encontrado is not None:
                return encontrado

        self._rolar_chat_para_baixo()
        return None

    def _enviar_texto_chat_aberto(self, texto: str) -> bool:
        """Digita e envia uma mensagem de texto diretamente no chat aberto (#main)."""
        campo_msg = self.page.locator("div[contenteditable='true'][data-tab='10'], footer div[contenteditable='true']")
        if campo_msg.count() > 0:
            campo_msg.first.click(timeout=5000)
            campo_msg.first.fill(texto.strip())
            self.page.keyboard.press("Enter")
            time.sleep(0.8)
            self._rolar_chat_para_baixo()
            return True
        return False

    def responder_mensagem_nota(
        self,
        numero_nota: str,
        mensagem_resposta: str,
        origem_contato: Optional[str] = None,
        mensagem_fallback: Optional[str] = None,
        max_rolagens: int = 0,
    ) -> bool:
        """
        Localiza a mensagem da nota no WhatsApp Web (rolando até max_rolagens se necessário)
        e envia resposta citando-a. Se não localizar e houver mensagem_fallback, envia aviso
        direto no chat informando o número da nota.
        """
        if not mensagem_resposta or not mensagem_resposta.strip():
            return False

        try:
            alvo = self._localizar_balao_nota(
                numero_nota,
                origem_contato=origem_contato,
                max_rolagens=max_rolagens,
            )
            if alvo is None:
                if mensagem_fallback and mensagem_fallback.strip():
                    alvo_fixo = (self.chat_alvo or "").strip()
                    destino_chat = alvo_fixo if alvo_fixo else origem_contato
                    chat_atual = self._obter_chat_aberto_atual() or ""
                    if destino_chat and destino_chat not in ("Chat_Ativo", "Loja_WhatsApp") and not self._chat_corresponde_destino(chat_atual, destino_chat):
                        print(f"[WhatsApp] Aviso: chat '{destino_chat}' não confirmado para enviar fallback da NF {numero_nota}.")
                        return False
                    if self._enviar_texto_chat_aberto(mensagem_fallback):
                        print(f"[WhatsApp] 💬 Mensagem da NF {numero_nota} estava antiga; aviso direto enviado no chat!")
                        return True
                print(f"[WhatsApp] Aviso: mensagem da NF {numero_nota} não encontrada para responder no chat.")
                return False

            print(f"[WhatsApp] Respondendo mensagem da NF {numero_nota} no chat...")
            alvo.scroll_into_view_if_needed()
            time.sleep(0.3)

            try:
                self.page.mouse.move(10, 10)
            except Exception:
                pass

            bolha_interna = alvo.locator("div[data-pre-plain-text], span.selectable-text").first
            alvo_hover = bolha_interna if bolha_interna.count() > 0 else alvo
            try:
                alvo_hover.hover(timeout=5000)
            except Exception:
                try:
                    alvo_hover.hover(force=True, timeout=3000)
                except Exception:
                    pass
            time.sleep(0.5)

            abriu_resposta = False
            seletor_item_responder = (
                "[role='menuitem']:has-text('Responder'), [role='menuitem']:has-text('Reply'), "
                "div[aria-label='Responder'], div[aria-label='Reply'], li:has-text('Responder')"
            )

            # Estratégia A: botão de menu (seta) que aparece no hover do balão
            btn_menu = alvo.locator(
                "button[aria-label*='Menu' i], div[aria-label*='Menu' i], "
                "span[data-icon='down-context'], [data-testid='menu-context-icon']"
            )
            if btn_menu.count() > 0 and btn_menu.first.is_visible():
                try:
                    btn_menu.first.click(timeout=3000)
                    time.sleep(0.4)
                    item_resp = self.page.locator(seletor_item_responder)
                    if item_resp.count() > 0 and item_resp.first.is_visible():
                        item_resp.first.click(timeout=5000)
                        time.sleep(0.5)
                        abriu_resposta = True
                except Exception:
                    pass

            # Estratégia B: clique com botão direito no balão -> "Responder"
            if not abriu_resposta:
                try:
                    alvo_hover.click(button="right", force=True, timeout=5000)
                    time.sleep(0.5)
                    item_resp = self.page.locator(seletor_item_responder)
                    if item_resp.count() > 0 and item_resp.first.is_visible():
                        item_resp.first.click(timeout=5000)
                        time.sleep(0.5)
                        abriu_resposta = True
                    else:
                        self.page.keyboard.press("Escape")
                except Exception:
                    pass

            if not abriu_resposta:
                self._rolar_chat_para_baixo()
                if mensagem_fallback and mensagem_fallback.strip() and self._enviar_texto_chat_aberto(mensagem_fallback):
                    print(f"[WhatsApp] 💬 Aviso direto enviado para a NF {numero_nota}!")
                    return True
                print(f"[WhatsApp] Aviso: opção 'Responder' não apareceu para a NF {numero_nota}.")
                return False

            if self._enviar_texto_chat_aberto(mensagem_resposta):
                print(f"[WhatsApp] 💬 Resposta enviada na mensagem da NF {numero_nota}!")
                return True

            self.page.keyboard.press("Escape")
            self._rolar_chat_para_baixo()
            return False
        except Exception as err:
            print(f"[WhatsApp] Aviso ao responder à mensagem da NF {numero_nota}: {err}")
            return False

    @staticmethod
    def _balao_tem_joinha_visivel(alvo) -> bool:
        """Confirma se existe um selo de reação 👍 realmente visível no balão."""
        try:
            reacoes = alvo.locator(
                "button[aria-label*='👍'], [role='button'][aria-label*='👍'], "
                "[aria-label*='reação 👍' i], [aria-label*='reagiu com 👍' i], "
                "img[alt='👍'], [data-emoji='👍']"
            )
            qtd = reacoes.count()
            if not isinstance(qtd, int) or qtd <= 0:
                return False
            for idx in range(qtd):
                try:
                    if reacoes.nth(idx).is_visible() is True:
                        return True
                except Exception:
                    continue
            return False
        except Exception:
            return False

    def reagir_mensagem_nota_lancada(self, numero_nota: str, origem_contato: Optional[str] = None) -> bool:
        """
        Localiza a mensagem correspondente à nota lançada no WhatsApp Web
        e reage com o emoji 👍 para confirmar à loja o lançamento bem-sucedido.
        Se origem_contato for informada, abre a conversa da loja antes de reagir.
        """
        try:
            print(f"[WhatsApp] Procurando mensagem da NF {numero_nota} para reagir com 👍...")
            alvo = self._localizar_balao_nota(numero_nota, origem_contato=origem_contato)
            if alvo is None:
                print(f"[WhatsApp] Aviso: mensagem da NF {numero_nota} não encontrada no chat aberto para reagir.")
                return False

            alvo.scroll_into_view_if_needed()
            time.sleep(0.3)

            if self._balao_tem_joinha_visivel(alvo):
                print(f"[WhatsApp] 👍 NF {numero_nota} já possui reação 👍 visível no chat.")
                return True

            # Move o ponteiro para o canto antes para limpar tooltips residuais de reações anteriores
            try:
                self.page.mouse.move(10, 10)
            except Exception:
                pass

            # Tenta hover no balão interno (com fallback force=True se algum overlay interceptar)
            bolha_interna = alvo.locator("div[data-pre-plain-text], span.selectable-text").first
            alvo_hover = bolha_interna if bolha_interna.count() > 0 else alvo
            try:
                alvo_hover.hover(timeout=5000)
            except Exception:
                try:
                    alvo_hover.hover(force=True, timeout=3000)
                except Exception:
                    pass
            time.sleep(0.6)

            btn_react = alvo.locator("[aria-label='Reagir']")
            if btn_react.count() == 0:
                btn_react = alvo.locator(
                    "button[aria-label*='Reagir'], div[aria-label*='Reagir'], "
                    "button[aria-label*='React'], div[aria-label*='React'], "
                    "[data-testid='reaction-button'], span[data-icon='react'], span[data-icon='smiley']"
                )
            abriu_menu = False

            if btn_react.count() > 0 and btn_react.first.is_visible():
                btn_react.first.click(timeout=5000)
                time.sleep(0.7)
                abriu_menu = True
            else:
                # Plano B: clique com botão direito no balão -> "Reagir"
                try:
                    alvo_hover.click(button="right", force=True, timeout=5000)
                    time.sleep(0.5)
                    item_reagir = self.page.locator(
                        "[role='menuitem']:has-text('Reagir'), div[aria-label='Reagir'], li:has-text('Reagir')"
                    )
                    if item_reagir.count() > 0 and item_reagir.first.is_visible():
                        item_reagir.first.click(timeout=5000)
                        time.sleep(0.7)
                        abriu_menu = True
                    else:
                        self.page.keyboard.press("Escape")
                except Exception:
                    pass

            if not abriu_menu:
                print(f"[WhatsApp] Aviso: botão 'Reagir' não apareceu para a NF {numero_nota}.")
                return False

            # Procura e clica no 👍 exclusivamente FORA de #main e #pane-side (no popup flutuante)
            coords_joinha = self.page.evaluate("""() => {
                const candidatos = document.querySelectorAll(
                    "[aria-label*='👍'], [aria-label*='polegar' i], [aria-label*='thumbs' i], " +
                    "[data-emoji='👍'], img[alt='👍'], span, button, div[role='button']"
                );
                for (const el of candidatos) {
                    if (el.closest('#main') || el.closest('#pane-side')) continue;
                    const rect = el.getBoundingClientRect();
                    if (rect.width <= 0 || rect.height <= 0 || rect.width > 120 || rect.height > 120) continue;
                    const aria = (el.getAttribute('aria-label') || '').toLowerCase();
                    const alt = (el.getAttribute('alt') || '');
                    const emoji = (el.getAttribute('data-emoji') || '');
                    const txt = (el.textContent || '').trim();
                    if (
                        emoji === '👍' || alt === '👍' || txt === '👍' ||
                        aria.includes('👍') || aria.includes('polegar') || aria.includes('thumbs')
                    ) {
                        return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
                    }
                }
                return null;
            }""")

            if coords_joinha:
                self.page.mouse.click(coords_joinha["x"], coords_joinha["y"])
                try:
                    self.page.mouse.move(10, 10)
                except Exception:
                    pass

                # Aguarda e confirma dentro do próprio balão se o selo 👍 apareceu visível
                confirmou_joinha = False
                for _ in range(4):
                    time.sleep(0.4)
                    if self._balao_tem_joinha_visivel(alvo):
                        confirmou_joinha = True
                        break

                if confirmou_joinha:
                    # Mantém o chat rolado para o final (mensagens mais recentes) após reagir
                    try:
                        self.page.evaluate("""() => {
                            const app = document.querySelector('#main [role="application"]');
                            const scrollArea = app ? app.parentElement : document.querySelector('#main div.copyable-area');
                            if (scrollArea) scrollArea.scrollTop = scrollArea.scrollHeight;
                        }""")
                    except Exception:
                        pass
                    print(f"[WhatsApp] 👍 Reação adicionada na mensagem da NF {numero_nota}!")
                    return True

                print(f"[WhatsApp] Aviso: clique em ({int(coords_joinha['x'])}, {int(coords_joinha['y'])}) realizado, mas a reação 👍 não apareceu no balão da NF {numero_nota}.")
                return False

            # Diagnóstico: lista apenas elementos visíveis fora de #main e #pane-side
            labels_debug = []
            try:
                labels_debug = self.page.evaluate("""() => {
                    const els = document.querySelectorAll("button, [role='button'], [aria-label], img[alt]");
                    const res = [];
                    for (const el of els) {
                        if (el.closest('#main') || el.closest('#pane-side')) continue;
                        const rect = el.getBoundingClientRect();
                        if (rect.width <= 0 || rect.height <= 0) continue;
                        const info = el.getAttribute('aria-label') || el.getAttribute('alt') || (el.textContent || '').trim();
                        if (info) res.push(info.slice(0, 40));
                    }
                    return res.slice(-15);
                }""")
            except Exception:
                pass
            print(f"[WhatsApp] Aviso: menu de reação abriu, mas o emoji 👍 não foi localizado fora do #main. Opções vistas: {labels_debug}")
            self.page.keyboard.press("Escape")
            return False
        except Exception as e:
            print(f"[WhatsApp] Aviso ao reagir à mensagem da NF {numero_nota}: {e}")
            return False

    def enviar_alerta(self, numero_destinatario: str, mensagem_alerta: str) -> bool:
        """
        Envia uma mensagem de alerta para um número de WhatsApp específico configurado na interface.
        Exemplo de número: 5511999998888 ou o nome exato do contato.
        """
        if not numero_destinatario or not numero_destinatario.strip():
            return False

        destino = numero_destinatario.strip()
        print(f"[WhatsApp - Alerta] Enviando notificação para '{destino}'...")

        try:
            chat_anterior = self._obter_chat_aberto_atual() or ""
            abriu_destino = self._chat_corresponde_destino(chat_anterior, destino)
            if not abriu_destino:
                abriu_destino = bool(self._abrir_chat_por_nome_ou_numero(destino, permitir_url_direta=True))

            chat_atual = self._obter_chat_aberto_atual() or ""
            chat_grupo_alvo = (self.chat_alvo or "").strip().lower()
            destino_confirmado = self._chat_corresponde_destino(chat_atual, destino) or (
                abriu_destino
                and bool(chat_atual)
                and chat_atual != chat_anterior
                and (not chat_grupo_alvo or chat_atual.strip().lower() != chat_grupo_alvo or destino.lower() == chat_grupo_alvo)
            )

            # Trava de segurança: nunca envia alerta no chat errado
            if not destino_confirmado:
                print(
                    f"[WhatsApp - Alerta] ⚠️ Não foi possível confirmar o chat '{destino}' "
                    f"(chat aberto: '{chat_atual}'). Alerta abortado para evitar envio na conversa errada."
                )
                return False

            # 2. Caixa de digitação da mensagem
            campo_msg = self.page.locator("div[contenteditable='true'][data-tab='10'], footer div[contenteditable='true']")
            if campo_msg.count() > 0:
                campo_msg.first.click(timeout=5000)
                campo_msg.first.fill(mensagem_alerta)
                self.page.keyboard.press("Enter")
                time.sleep(1)
                print(f"[WhatsApp - Alerta] Notificação enviada com sucesso para '{destino}'!")
                return True

            return False
        except Exception as e:
            print(f"[WhatsApp - Alerta] Erro ao enviar alerta: {e}")
            registrar_excecao_log(f"WhatsApp alerta {destino}", e)
            salvar_screenshot_diagnostico(
                self.page,
                "zap_alerta_erro",
                diretorio=ERROS_PRINTS_DIR,
                rotulo_log="WhatsApp",
            )
            self._limpar_busca_whatsapp()
            return False

    def fechar(self) -> None:
        try:
            if self.context:
                self.context.close()
            if self._playwright and not self._external_playwright:
                self._playwright.stop()
        except Exception:
            pass
