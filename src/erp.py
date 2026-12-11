import re
import time
from datetime import datetime
from typing import Dict, Any, Optional
from playwright.sync_api import sync_playwright, BrowserContext, Page, Dialog
from .config import (
    ERP_SESSION_DIR,
    ERP_URL,
    ERP_USUARIO,
    ERP_SENHA,
    ERROS_PRINTS_DIR,
    MODO_TESTE,
)
from .database import atualizar_status_nota, registrar_falha_lancamento, obter_nota_por_id
from .diagnostics import registrar_excecao_log, salvar_screenshot_diagnostico
from .reporter import (
    registrar_nota_lancada,
    registrar_duplicidade,
    registrar_produto_sem_cadastro,
    registrar_medicamento_controlado,
    registrar_nota_inexistente,
    registrar_outro_erro,
    registrar_nota_sem_boleto,
    registrar_boleto_divergente,
)


class ERPLancador:
    def __init__(
        self,
        headless: Optional[bool] = None,
        url: Optional[str] = None,
        usuario: Optional[str] = None,
        senha: Optional[str] = None,
        playwright_instance=None,
    ):
        if headless is None:
            self.headless = not MODO_TESTE
        else:
            self.headless = headless

        self.url = (url or ERP_URL).strip()
        self.usuario = (usuario or ERP_USUARIO).strip()
        self.senha = (senha or ERP_SENHA).strip()

        self._external_playwright = playwright_instance is not None
        self._playwright = playwright_instance
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        self.dialog_mensagem: Optional[str] = None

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
        """Fecha eventuais abas/popups extras abertos pelo ERP para poupar RAM."""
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
        """Inicializa o navegador com perfil persistente para o ERP."""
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
            user_data_dir=str(ERP_SESSION_DIR),
            headless=self.headless,
            viewport={"width": 1366, "height": 850},
            user_agent=user_agent_desktop,
            locale="pt-BR",
            args=args,
        )
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self.page.on("dialog", self._ao_receber_dialogo)

    def _ao_receber_dialogo(self, dialog: Dialog) -> None:
        """Captura mensagens de alerta nativas do navegador."""
        self.dialog_mensagem = dialog.message
        print(f"[ERP - Alerta do Sistema] {dialog.message}")
        try:
            dialog.accept()
        except Exception:
            pass

    def verificar_ou_recuperar_sessao(self) -> bool:
        """
        Auto-recuperação de sessão: detecta se a sessão do ERP expirou ou foi desconectada
        e refaz o login automaticamente sem travar o robô.
        """
        try:
            if not self.page or self.page.is_closed():
                print("[ERP - Auto-Recuperação] 🔄 Janela do ERP fechada detectada! Reabrindo e reconectando...")
                self.iniciar()
                return self.login_e_navegar_para_entrada()

            self._fechar_abas_extras()
            url_atual = self.page.url.lower()

            # 1. Se foi deslogado (voltou para login.pod ou tela de login inicial visível)
            precisa_login = (
                "login.pod" in url_atual
                or self.page.get_by_role("textbox", name="Usuário", exact=True).count() > 0
            )
            if precisa_login:
                # Confirma se já não está dentro do módulo Rec_1020 antes de forçar login
                texto_rapido = ""
                try:
                    texto_rapido = self.page.inner_text("body").upper()
                except Exception:
                    pass
                if "NÃO IMPORTADAS" not in texto_rapido and "IMPORTAR [F2]" not in texto_rapido:
                    print("[ERP - Auto-Recuperação] 🔄 Sessão expirada detectada! Reconectando ao ERP automaticamente...")
                    return self.login_e_navegar_para_entrada()

            # 2. Se a segunda tela de senha (Usuário*) estiver visível, confirma ela
            campo_usuario_sec = self.page.get_by_role("textbox", name="Usuário*")
            if campo_usuario_sec.count() > 0:
                print("[ERP - Auto-Recuperação] Confirmando autenticação secundária do módulo de Entrada...")
                campo_usuario_sec.first.fill(self.usuario)
                self.page.get_by_role("textbox", name="Senha*").first.fill(self.senha)
                self.page.get_by_role("button", name="OK").click()
                time.sleep(2)
                return True

            # 3. Se já estiver na tela de Entrada de NF-e (Rec_1020), não faz nada, está perfeita!
            texto_pagina = self.page.inner_text("body").upper()
            if any(termo in texto_pagina for termo in ["NÃO IMPORTADAS", "NAO IMPORTADAS", "FILTROS AVANÇADOS", "FILTROS AVANCADOS", "REC_1020", "IMPORTAR [F2]"]):
                return True

            # 4. Se estiver logado mas fora da tela de Entrada (ex: no menu principal)
            print("[ERP - Auto-Recuperação] Reposicionando na tela de Entrada de NF-e através do menu...")
            return self.navegar_menu_para_entrada()

        except Exception as e:
            if "closed" in str(e).lower():
                try:
                    print("[ERP - Auto-Recuperação] 🔄 Navegador do ERP foi fechado. Reabrindo sessão...")
                    self.iniciar()
                    return self.login_e_navegar_para_entrada()
                except Exception as err_reabrir:
                    print(f"[ERP - Auto-Recuperação] Falha ao reabrir ERP: {err_reabrir}")
                    return False
            print(f"[ERP - Auto-Recuperação] Aviso ao checar sessão: {e}")
            return False

    def navegar_menu_para_entrada(self) -> bool:
        """Navega pelo menu Compras -> Entradas -> Entrada NF-e sem refazer o login inicial."""
        try:
            print("[ERP] Navegando: Compras -> Entradas de Mercadorias -> Entrada de Mercadorias NF-e...")
            self.page.locator("a").filter(has_text=re.compile(r"^Compras$")).first.click(timeout=8000)
            time.sleep(1)
            self.page.locator("a").filter(has_text=re.compile(r"^Entradas de Mercadorias$")).click(timeout=8000)
            time.sleep(1)
            self.page.get_by_role("link", name="Entrada de Mercadorias NF-e").click(timeout=8000)
            time.sleep(2)

            campo_usuario_sec = self.page.get_by_role("textbox", name="Usuário*")
            if campo_usuario_sec.count() > 0:
                print("[ERP] Confirmando autenticação do módulo de Entrada de NF-e...")
                campo_usuario_sec.first.fill(self.usuario)
                self.page.get_by_role("textbox", name="Senha*").first.fill(self.senha)
                self.page.get_by_role("button", name="OK").click()
                time.sleep(2)

            return True
        except Exception as e:
            print(f"[ERP] Aviso ao navegar no menu: {e}. Tentando login completo...")
            return self.login_e_navegar_para_entrada()

    def login_e_navegar_para_entrada(self) -> bool:
        """Executa o login no ERP e navega até a tela de Entrada de Mercadorias NF-e."""
        try:
            print(f"[ERP] Acessando Central ERP: {self.url}...")
            self.page.goto(self.url, wait_until="load", timeout=60000)

            # 1. Login inicial
            campo_usuario = self.page.get_by_role("textbox", name="Usuário")
            if campo_usuario.count() > 0:
                print(f"[ERP] Efetuando login inicial (Usuário: {self.usuario})...")
                campo_usuario.first.fill(self.usuario)
                self.page.get_by_role("textbox", name="Senha").first.fill(self.senha)
                self.page.get_by_role("button", name="Login [F2]").click()
                time.sleep(2)

            # 2. Navegação no menu
            print("[ERP] Navegando: Compras -> Entradas de Mercadorias -> Entrada de Mercadorias NF-e...")
            try:
                self.page.locator("a").filter(has_text=re.compile(r"^Compras$")).first.click(timeout=10000)
                time.sleep(1)
                self.page.locator("a").filter(has_text=re.compile(r"^Entradas de Mercadorias$")).click(timeout=10000)
                time.sleep(1)
                self.page.get_by_role("link", name="Entrada de Mercadorias NF-e").click(timeout=10000)
                time.sleep(2)
            except Exception as e:
                print(f"[ERP] Aviso na navegação do menu (verificando se já está na tela): {e}")

            # 3. Segunda autenticação
            campo_usuario_sec = self.page.get_by_role("textbox", name="Usuário*")
            if campo_usuario_sec.count() > 0:
                print("[ERP] Confirmando autenticação do módulo de Entrada de NF-e...")
                campo_usuario_sec.first.fill(self.usuario)
                self.page.get_by_role("textbox", name="Senha*").first.fill(self.senha)
                self.page.get_by_role("button", name="OK").click()
                time.sleep(2)

            print("[ERP] Tela de Entrada de Mercadorias NF-e pronta.")
            return True
        except Exception as e:
            print(f"[ERP - Erro de Conexão] Falha ao acessar/logar no ERP: {e}")
            return False

    def _selecionar_filtro(self, nome_opcao: str) -> None:
        """Seleciona o botão de opção (radio) no grupo Seleção (Não Importadas / Importadas)."""
        selecionou = False
        try:
            radio = self.page.get_by_label(re.compile(f"^{re.escape(nome_opcao)}", re.IGNORECASE))
            if radio.count() > 0:
                radio.first.check()
                selecionou = True
            else:
                rotulo = self.page.locator(f"label:has-text('{nome_opcao}'), span:has-text('{nome_opcao}')")
                if rotulo.count() > 0:
                    rotulo.first.click()
                    selecionou = True
                else:
                    termo = "nao" if "não" in nome_opcao.lower() else "import"
                    self.page.locator(f"input[type='radio'][value*='{termo}']").first.check()
                    selecionou = True
        except Exception as e:
            print(f"[ERP] Aviso ao selecionar filtro '{nome_opcao}': {e}")

        if selecionou:
            time.sleep(0.5)
            self._aguardar_carregamento_erp(timeout_segundos=20.0)

    @staticmethod
    def _texto_indica_ms_lote(txt: str) -> bool:
        """Identifica o modal 'Registros MS/Lote novos ou inválidos [Cad_0160]' de controlados/antimicrobianos."""
        txt_up = (txt or "").upper()
        if "REGISTROS MS/LOTE" in txt_up:
            return True
        if "MEDICAMENTOS PENDENTES DE AJUSTE" in txt_up:
            return True
        if "DIGITAR REG. MS" in txt_up and ("FINALIZAR" in txt_up or "ABORTAR IMPORTA" in txt_up):
            return True
        return False

    @classmethod
    def _texto_indica_contas_a_pagar(cls, txt: str) -> bool:
        """Identifica a tela financeira 'Lançamento Contas a Pagar (NF-e) [Cad_0160]' sem colidir com MS/Lote."""
        txt_up = (txt or "").upper()
        if cls._texto_indica_ms_lote(txt_up):
            return False
        if "LANÇAMENTO CONTAS A PAGAR" in txt_up or "LANCAMENTO CONTAS A PAGAR" in txt_up:
            return True
        if "TOTAL DUPLICATAS" in txt_up and (
            "COM CONTAS A PAGAR" in txt_up or "SEM CONTAS A PAGAR" in txt_up
        ):
            return True
        if "CAD_0160]" in txt_up and (
            "TOTAL DUPLICATAS" in txt_up or "TOTAL NOTA" in txt_up
        ):
            return True
        return False

    def _analisar_contas_a_pagar(self, numero_nota: str) -> Dict[str, Any]:
        """Lê e analisa a tela Lançamento Contas a Pagar (NF-e) [Cad_0160]."""
        time.sleep(2)
        resultado_financeiro = {
            "tela_financeira_aberta": False,
            "linha_nota_encontrada": False,
            "sem_boleto": False,
            "divergencia": False,
            "diferenca": 0.0,
        }

        texto_pagina = self.page.inner_text("body")

        escopos_candidatos = []
        qtd_iframes = self.page.locator("iframe").count()
        for idx_f in range(qtd_iframes - 1, -1, -1):
            try:
                fr_loc = self.page.frame_locator("iframe").nth(idx_f)
                txt_f = fr_loc.locator("body").inner_text(timeout=1500)
                if self._texto_indica_contas_a_pagar(txt_f):
                    escopos_candidatos.append(fr_loc)
            except Exception:
                pass

        if self._texto_indica_contas_a_pagar(texto_pagina):
            escopos_candidatos.append(self.page)

        tela_financeira_aberta = len(escopos_candidatos) > 0
        if not tela_financeira_aberta:
            return resultado_financeiro

        resultado_financeiro["tela_financeira_aberta"] = True

        print(f"[ERP - Financeiro] Tela de Contas a Pagar detectada. Analisando valores da NF {numero_nota}...")

        try:
            # 1. Localiza a linha exata da nota na tabela do Cad_0160 (aguardando carregamento AJAX e checando iframes)
            celulas_textos = []

            def _extrair_celulas_validas(candidato_tr) -> list:
                if candidato_tr.locator("table").count() > 0:
                    return []
                cels = candidato_tr.locator("td, div[role='cell'], div[role='gridcell']")
                return [cels.nth(k).inner_text().strip() for k in range(cels.count())]

            def _texto_contem_nota(txt: str) -> bool:
                num_alvo = str(numero_nota).strip()
                num_sem_zero = num_alvo.lstrip("0") or num_alvo
                return (num_alvo in txt) or (num_sem_zero in txt)

            def _linha_parece_cad0160(textos: list) -> bool:
                if len(textos) < 6:
                    return False
                # Nunca confunde linha da grade de fundo do Rec_1020 com a tabela do Cad_0160
                for c in textos:
                    c_up = c.strip().upper()
                    if c_up in ("NÃO IMPORTADA", "NAO IMPORTADA", "IMPORTADA", "DESPREZADA"):
                        return False
                idx_n = -1
                for idx, t in enumerate(textos):
                    if _texto_contem_nota(t):
                        idx_n = idx
                        break
                if idx_n == -1:
                    return False
                for idx in range(idx_n + 1, len(textos)):
                    if re.search(r"\b\d{2}/\d{2}/\d{4}\b", textos[idx]):
                        return idx + 2 < len(textos)
                return False

            def _buscar_no_escopo(escopo) -> list:
                # Primeiro tenta dentro da tabela que contém os cabeçalhos do Cad_0160
                tabela_cad = escopo.locator("table:has-text('Total Nota'):has-text('Total Duplicatas')")
                if tabela_cad.count() > 0:
                    linhas_cad = tabela_cad.last.locator("tr")
                    for i in range(linhas_cad.count() - 1, -1, -1):
                        txt = linhas_cad.nth(i).inner_text()
                        if _texto_contem_nota(txt) and "Total Nota" not in txt:
                            textos = _extrair_celulas_validas(linhas_cad.nth(i))
                            if _linha_parece_cad0160(textos):
                                return textos

                # Fallback para grid com cabeçalho separado apenas dentro do escopo Cad_0160 validado
                linhas = escopo.locator("table tr, div[role='row']")
                for i in range(linhas.count() - 1, -1, -1):
                    txt = linhas.nth(i).inner_text()
                    if _texto_contem_nota(txt) and "Total Nota" not in txt:
                        textos = _extrair_celulas_validas(linhas.nth(i))
                        if _linha_parece_cad0160(textos):
                            return textos
                return []

            # Faz até 10 tentativas (~8s extras) apenas nos escopos onde o Cad_0160 foi confirmado
            for tentativa in range(10):
                for escopo in escopos_candidatos:
                    try:
                        celulas_textos = _buscar_no_escopo(escopo)
                        if celulas_textos:
                            break
                    except Exception:
                        pass
                if celulas_textos:
                    break
                if tentativa < 9:
                    time.sleep(0.8)

            if not celulas_textos:
                print(f"[ERP - Financeiro] Aviso: tabela do Cad_0160 não exibiu os valores da NF {numero_nota} a tempo (ignorado para evitar falso 'sem boleto').")
                return resultado_financeiro

            resultado_financeiro["linha_nota_encontrada"] = True

            fornecedor = "Desconhecido"
            tot_nota_val = 0.0
            tot_dup_val = 0.0
            qtd_parc_val = 0

            def _converter_valor(v_str: str) -> float:
                try:
                    limpo = re.sub(r"[^\d,\.]", "", str(v_str))
                    if not limpo:
                        return 0.0
                    if "," in limpo and "." in limpo:
                        limpo = limpo.replace(".", "").replace(",", ".")
                    elif "," in limpo:
                        limpo = limpo.replace(",", ".")
                    return float(limpo.strip())
                except Exception:
                    return 0.0

            if celulas_textos:
                total_celulas = len(celulas_textos)

                # Localiza a célula exata do número da nota (priorizando igualdade exata com/sem zeros à esquerda)
                idx_nota = 0
                num_alvo = str(numero_nota).strip()
                num_sem_zero = num_alvo.lstrip("0") or num_alvo
                encontrou_nota = False
                for idx, c_txt in enumerate(celulas_textos):
                    c_limpo = c_txt.strip()
                    if c_limpo in (num_alvo, num_sem_zero) or (c_limpo.isdigit() and (c_limpo.lstrip("0") or c_limpo) == num_sem_zero):
                        idx_nota = idx
                        encontrou_nota = True
                        break
                if not encontrou_nota:
                    padrao_nf = re.compile(rf"\b0*{re.escape(num_sem_zero)}\b")
                    for idx, c_txt in enumerate(celulas_textos):
                        if padrao_nf.search(c_txt):
                            idx_nota = idx
                            encontrou_nota = True
                            break
                if not encontrou_nota:
                    for idx, c_txt in enumerate(celulas_textos):
                        if num_alvo in c_txt or num_sem_zero in c_txt:
                            idx_nota = idx
                            break

                # Localiza a Data de Emissão (DD/MM/AAAA) APÓS o número da nota
                idx_data = -1
                for idx in range(idx_nota + 1, total_celulas):
                    if re.search(r"\b\d{2}/\d{2}/\d{4}\b", celulas_textos[idx]):
                        idx_data = idx
                        break

                if idx_data != -1 and idx_data + 2 < total_celulas:
                    tot_nota_val = _converter_valor(celulas_textos[idx_data + 1])
                    tot_dup_val = _converter_valor(celulas_textos[idx_data + 2])
                    if idx_data + 3 < total_celulas:
                        try:
                            qtd_parc_val = int(re.sub(r"\D", "", celulas_textos[idx_data + 3]) or 1)
                        except Exception:
                            qtd_parc_val = 1

                for c_txt in celulas_textos[:idx_nota]:
                    if len(c_txt) > 3 and not re.search(r"^\d+$", c_txt) and not re.search(r"\d{2}/\d{2}/\d{4}", c_txt):
                        fornecedor = c_txt
                        break
                if fornecedor == "Desconhecido":
                    for c_txt in celulas_textos:
                        if len(c_txt) > 3 and not re.search(r"^\d+$", c_txt) and not re.search(r"\d{2}/\d{2}/\d{4}", c_txt):
                            fornecedor = c_txt
                            break

            print(f"[ERP - Financeiro] Fornecedor: {fornecedor}")
            print(f"[ERP - Financeiro] Total Nota: R$ {tot_nota_val:.2f} | Total Duplicatas: R$ {tot_dup_val:.2f} | Parcelas: {qtd_parc_val}")

            # 1. Regra de Sem Boleto
            if tot_dup_val <= 0.0 or qtd_parc_val == 0:
                msg = f"Nota sem boletos/duplicatas geradas no Contas a Pagar (Total Nota: R$ {tot_nota_val:.2f})"
                print(f"[ERP - Financeiro] ⚠️ {msg}")
                registrar_nota_sem_boleto(numero_nota, fornecedor, f"{tot_nota_val:.2f}", msg)
                resultado_financeiro["sem_boleto"] = True
            else:
                # 2. Regra de Boleto maior que a nota além de R$ 7,00
                diferenca = tot_dup_val - tot_nota_val
                if diferenca > 7.00:
                    msg = f"Boleto (R$ {tot_dup_val:.2f}) é maior que a nota (R$ {tot_nota_val:.2f}) em R$ {diferenca:.2f} (excede tolerância de R$ 7,00)"
                    print(f"[ERP - Financeiro] ⚠️ {msg}")
                    registrar_boleto_divergente(numero_nota, fornecedor, f"{tot_nota_val:.2f}", f"{tot_dup_val:.2f}", f"{diferenca:.2f}", msg)
                    resultado_financeiro["divergencia"] = True
                    resultado_financeiro["diferenca"] = diferenca
                else:
                    print(f"[ERP - Financeiro] ✅ Boletos em conformidade (Diferença de R$ {diferenca:.2f} dentro da tolerância de R$ 7,00).")

            return resultado_financeiro

        except Exception as e:
            print(f"[ERP - Financeiro] Aviso na extração de Contas a Pagar: {e}")
            return resultado_financeiro

    def lancar_nota(self, id_unico: str, numero_nota: str, origem_contato: str) -> Dict[str, Any]:
        """Fluxo inteligente com auto-recuperação de sessão, duplicidade e auditoria financeira."""
        self.dialog_mensagem = None
        nota_info = obter_nota_por_id(id_unico)
        msg_recheck = (nota_info.get("mensagem_erro") or "") if nota_info else ""
        # A conferência de reenvio continua válida entre as tentativas (status vira 'aguardando_retry'
        # mas o marcador 'recheck_duplicidade:' permanece na mensagem).
        eh_recheck_duplicidade = bool(
            nota_info
            and nota_info.get("status") in ("verificar_duplicidade", "aguardando_retry")
            and msg_recheck.startswith("recheck_duplicidade:")
        )
        status_original_recheck = "lancado" if msg_recheck.startswith("recheck_duplicidade:lancado") else "duplicada_erp"
        print(f"\n[ERP] Iniciando processamento da NF: {numero_nota} (Origem: {origem_contato})...")

        # Auto-recuperação de sessão caso tenha expirado
        if not self.verificar_ou_recuperar_sessao():
            msg = f"ERP indisponível no momento; NF {numero_nota} mantida na fila para próxima tentativa."
            print(f"[ERP - Adiado] {msg}")
            return {"status": "adiado", "mensagem": msg}

        try:
            # 0. Aguarda eventual carregamento (#divLoading), fecha modal residual e limpa filtros
            self._aguardar_carregamento_erp(timeout_segundos=15.0)
            if self._modal_visivel_aberto(incluir_iframe=True):
                self._fechar_iframe_ou_sair()
            self._aguardar_carregamento_erp(timeout_segundos=10.0)
            if self._modal_visivel_aberto(incluir_iframe=True):
                print("[ERP - Auto-Recuperação] Modal persistente detectado antes da nota. Recarregando tela Rec_1020...")
                try:
                    self._recarregar_e_reautenticar()
                except Exception as err_rec:
                    print(f"[ERP - Auto-Recuperação] Aviso ao recarregar tela: {err_rec}")
            self._limpar_filtros_tela()

            # 1. Garantir filtro 'Não Importadas'
            self._selecionar_filtro("Não Importadas")

            # 2. Filtros Avançados (protegido contra popup/overlay tardio)
            campo_nota = self._garantir_campo_nota_visivel()

            num_str = str(numero_nota).strip()
            if not self._preencher_filtro_nota(campo_nota, num_str):
                try:
                    campo_nota.first.fill("")
                except Exception:
                    pass
                msg = f"Nota {num_str} não existe no ERP (não apareceu na lista de filtro ao digitar)."
                if eh_recheck_duplicidade:
                    return self._registrar_falha_segura(
                        id_unico,
                        num_str,
                        origem_contato,
                        msg,
                        eh_recheck_duplicidade=True,
                        status_original_recheck=status_original_recheck,
                        max_tentativas=2,
                    )
                novo_status, tentativa_atual = registrar_falha_lancamento(
                    id_unico, msg, max_tentativas=2
                )
                if novo_status == "aguardando_retry":
                    print(
                        f"[ERP - Nova Tentativa {tentativa_atual}/2] Nota {num_str} não apareceu no filtro; "
                        f"nova checagem automática em ~30s."
                    )
                    return {"status": "aguardando_retry", "mensagem": msg}
                return self._marcar_nota_inexistente(id_unico, num_str, origem_contato, msg)

            # 4. Consultar em 'Não Importadas' e aguardar a grade atualizar para a nota filtrada
            print(f"[ERP] Consultando nota {numero_nota} no filtro 'Não Importadas'...")
            self.page.get_by_role("button", name="Consultar [F3]").first.click()
            time.sleep(1.5)

            num_sem_zero = num_str.lstrip("0") or num_str
            btn_submit = self.page.get_by_role("button", name="Submit")
            for _ in range(6):
                qtd_sub = btn_submit.count()
                if qtd_sub > 0:
                    try:
                        if self.page.locator(f"tr:has-text('{num_sem_zero}')").count() > 0 or qtd_sub == 1:
                            break
                    except Exception:
                        break
                time.sleep(0.5)
            nota_encontrada_em_nao_importadas = (btn_submit.count() > 0)

            # Se vazia em 'Não Importadas', verifica em 'Importadas'
            if not nota_encontrada_em_nao_importadas:
                print(f"[ERP] A tabela ficou vazia em 'Não Importadas'. Verificando se já foi lançada em 'Importadas'...")

                self._selecionar_filtro("Importadas")
                self.page.get_by_role("button", name="Consultar [F3]").first.click()
                time.sleep(2)

                btn_submit_importadas = self.page.get_by_role("button", name="Submit")
                nota_encontrada_em_importadas = (btn_submit_importadas.count() > 0)

                self._selecionar_filtro("Não Importadas")

                if nota_encontrada_em_importadas:
                    msg = f"Nota {numero_nota} já consta na aba de Importadas no ERP (Duplicidade)"
                    if eh_recheck_duplicidade:
                        print(f"[ERP - Duplicidade Confirmada] {msg} (preservando status '{status_original_recheck}').")
                        atualizar_status_nota(id_unico, status_original_recheck, None)
                        registrar_duplicidade(numero_nota, origem_contato, "Nota já lançada no ERP (confirmada ao reenviar no WhatsApp)")
                        return {"status": "duplicada_erp", "mensagem": msg}
                    return self._marcar_duplicidade(id_unico, numero_nota, origem_contato, msg)
                else:
                    msg = f"Nota {numero_nota} não foi localizada no sistema (nem em Não Importadas, nem em Importadas)"
                    return self._registrar_falha_segura(
                        id_unico,
                        numero_nota,
                        origem_contato,
                        msg,
                        eh_recheck_duplicidade=eh_recheck_duplicidade,
                        status_original_recheck=status_original_recheck,
                        max_tentativas=3,
                    )

            print(f"[ERP] Nota {numero_nota} localizada em 'Não Importadas'! Iniciando lançamento...")

            # 5. Selecionar nota (Submit) sem desmarcar caso já seja checkbox marcado
            try:
                alvo_sub = btn_submit.first
                if alvo_sub.get_attribute("type") == "checkbox" and alvo_sub.is_checked():
                    pass
                else:
                    alvo_sub.click()
            except Exception:
                btn_submit.first.click()
            time.sleep(1)

            # 6. Importar [F2]
            self.dialog_mensagem = None
            print("[ERP] Clicando em Importar [F2]...")
            self.page.get_by_role("button", name="Importar [F2]").first.click()

            # Aguarda até 25s pelo carregamento completo do iframe/modal interno (ou interrompe se surgir alerta nativo)
            sinais_etapa_importacao = (
                "CONTINUAR [F2]",
                "ABORTAR IMPORTA",
                "NOTAS IMPORTADAS",
                "NOTAS NÃO IMPORTADAS",
                "NOTAS NAO IMPORTADAS",
                "CADASTRO DE PRODUTOS",
                "RESUMO DA IMPORTA",
                "REGISTROS MS/LOTE",
                "LANÇAMENTO CONTAS A PAGAR",
                "LANCAMENTO CONTAS A PAGAR",
                "OBSERVAÇÕES DA NOTA",
                "OBSERVACOES DA NOTA",
            )
            for _ in range(50):
                if self.dialog_mensagem:
                    break
                pronto = False
                if self._encontrar_e_clicar_continuar(apenas_verificar=True):
                    pronto = True
                if not pronto:
                    txt_atual_up = self._coletar_textos_tela_e_iframes().upper()
                    if (
                        self._texto_indica_ms_lote(txt_atual_up)
                        or self._texto_indica_contas_a_pagar(txt_atual_up)
                        or any(s in txt_atual_up for s in sinais_etapa_importacao)
                    ):
                        pronto = True
                if pronto:
                    break
                time.sleep(0.5)

            # 7. Lê o Resumo/Modal de Importação ANTES de clicar em Continuar [F2] (captura rejeições e MS/Lote imediatos)
            importacao_confirmada_antes = False
            if (
                self.page.locator("iframe").count() > 0
                or self._modal_visivel_aberto(incluir_iframe=True)
                or self._encontrar_e_clicar_continuar(apenas_verificar=True)
            ):
                print("[ERP] Processando quadro/modal interno de importação...")
                estado_antes = self._inspecionar_estado_importacao(max_tentativas=4, espera_s=0.6)
                rejeicao_antes = self._tratar_rejeicao_importacao(estado_antes, id_unico, numero_nota, origem_contato)
                if rejeicao_antes is not None:
                    return rejeicao_antes
                importacao_confirmada_antes = estado_antes["importacao_confirmada"]

                try:
                    clicou_continuar = False
                    for _ in range(5):
                        if self._encontrar_e_clicar_continuar(apenas_verificar=False):
                            print("[ERP] Clicando em Continuar [F2] no quadro de importação...")
                            clicou_continuar = True
                            time.sleep(2)
                            break
                        if not self._modal_visivel_aberto(incluir_iframe=True):
                            break
                        time.sleep(0.5)
                    if not clicou_continuar and self._modal_visivel_aberto(incluir_iframe=True):
                        print("[ERP - Aviso] Quadro aberto sem conseguir clicar em Continuar [F2] no passo 7.")
                except Exception as err_frame:
                    print(f"[ERP] Aviso ao processar quadro de importação: {err_frame}")

            # 8. LEITURA E VALIDAÇÃO PÓS-CONTINUAR (aguarda confirmação real, Cad_0160 ou rejeição)
            print("[ERP] Analisando tela de resumo de importação...")
            estado_depois = self._inspecionar_estado_importacao(max_tentativas=10, espera_s=0.8)
            if importacao_confirmada_antes and not estado_depois["importacao_confirmada"]:
                estado_depois["importacao_confirmada"] = True

            rejeicao_depois = self._tratar_rejeicao_importacao(estado_depois, id_unico, numero_nota, origem_contato)
            if rejeicao_depois is not None:
                return rejeicao_depois

            texto_completo = estado_depois["texto"]
            importacao_confirmada = estado_depois["importacao_confirmada"]
            cad0160_detectado = estado_depois["cad0160_detectado"]

            # 9. AUDITORIA FINANCEIRA DA TELA DE CONTAS A PAGAR (CAD_0160)
            res_financeiro = self._analisar_contas_a_pagar(numero_nota)
            if not res_financeiro.get("tela_financeira_aberta") and self._texto_indica_ms_lote(
                self._coletar_textos_tela_e_iframes()
            ):
                rejeicao_ms = self._tratar_rejeicao_importacao(
                    {
                        "ms_lote_detectado": True,
                        "importacao_confirmada": False,
                        "texto": "",
                        "resumo_rejeitou": False,
                        "erro_produto_detectado": False,
                    },
                    id_unico,
                    numero_nota,
                    origem_contato,
                )
                if rejeicao_ms is not None:
                    return rejeicao_ms

            # 10. PROVA OBRIGATÓRIA DE LANÇAMENTO (anti-falso-positivo)
            # Exige confirmação explícita de "NOTAS IMPORTADAS >= 1" OU que a própria NF apareça na tabela do Cad_0160
            confirmada_diretamente = (
                importacao_confirmada
                or res_financeiro.get("linha_nota_encontrada", False)
            )
            if not confirmada_diretamente:
                # Releitura final antes do print caso um iframe tenha acabado de carregar tardiamente
                estado_tardio = self._inspecionar_estado_importacao(max_tentativas=1, espera_s=0)
                if estado_tardio["texto"].strip():
                    texto_completo = estado_tardio["texto"]
                rejeicao_tardia = self._tratar_rejeicao_importacao(estado_tardio, id_unico, numero_nota, origem_contato)
                if rejeicao_tardia is not None:
                    return rejeicao_tardia

                if not estado_tardio["importacao_confirmada"]:
                    print(
                        f"[ERP - Verificação] Importação da NF {numero_nota} sem confirmação visual direta. "
                        f"Validando status real no ERP..."
                    )
                    self._salvar_screenshot_erro(numero_nota)
                    esta_importada = self._confirmar_nota_importada_no_erp(numero_nota)
                    if esta_importada is not True:
                        detalhe_dialog = f" | Alerta: {self.dialog_mensagem}" if self.dialog_mensagem else ""
                        resumo_tela_curto = " ".join(texto_completo.split())[:160]
                        motivo_nao_lanc = (
                            f"NF {numero_nota} não foi confirmada como Importada no ERP"
                            f"{detalhe_dialog}. Tela: {resumo_tela_curto}"
                        )
                        print(f"[ERP - Bloqueado Anti-Falso-Positivo] {motivo_nao_lanc}")
                        return self._registrar_falha_segura(
                            id_unico,
                            numero_nota,
                            origem_contato,
                            motivo_nao_lanc,
                            eh_recheck_duplicidade=eh_recheck_duplicidade,
                            status_original_recheck=status_original_recheck,
                            max_tentativas=3,
                            ja_salvou_print=True,
                        )

            # 11. SAÍDA FINAL
            self._fechar_iframe_ou_sair()

            print(f"[ERP - Sucesso] Nota {numero_nota} lançada com sucesso!")
            atualizar_status_nota(id_unico, "lancado")
            registrar_nota_lancada(numero_nota, origem_contato, "Lançamento concluído com sucesso")
            return {
                "status": "lancado",
                "mensagem": "Lançamento concluído com sucesso",
                "financeiro": res_financeiro,
            }

        except Exception as e:
            mensagem_erro = f"Exceção durante lançamento: {str(e)}"
            print(f"[ERP - Erro] {mensagem_erro}")
            registrar_excecao_log(f"ERP lancar_nota NF {numero_nota}", e)
            res_falha = self._registrar_falha_segura(
                id_unico,
                numero_nota,
                origem_contato,
                mensagem_erro,
                eh_recheck_duplicidade=eh_recheck_duplicidade,
                status_original_recheck=status_original_recheck,
                max_tentativas=3,
            )

            self._fechar_iframe_ou_sair()
            try:
                if self.page and (self._modal_visivel_aberto(incluir_iframe=True) or self._eh_loading_erp_ativo()):
                    print("[ERP] Modal/loading persistente após falha; recarregando tela do ERP...")
                    self._recarregar_e_reautenticar()
            except Exception as rec_err:
                print(f"[ERP - Aviso] Falha ao resetar tela pós-erro: {rec_err}")

            return res_falha
        finally:
            self._limpar_filtros_tela()

    def _obter_campo_nota(self):
        """Localiza exclusivamente o campo de texto 'Número nota fiscal' (ignorando botões)."""
        campo = self.page.get_by_role("textbox", name="Número nota fiscal")
        if campo.count() > 0:
            return campo
        campo = self.page.locator("input[placeholder*='Número nota fiscal']")
        if campo.count() > 0:
            return campo
        return self.page.locator(
            "input[type='text'][name*='nota'], input[type='text'][id*='nota']"
        )

    def _recarregar_e_reautenticar(self) -> bool:
        """
        Recarrega a tela Rec_1020 e aguarda eventual popup de autenticação secundária (Usuário*)
        ou expiração de sessão antes de liberar a tela para cliques.
        """
        self.page.reload(wait_until="load", timeout=30000)
        for _ in range(6):
            try:
                if (
                    self.page.get_by_role("textbox", name="Usuário*").count() > 0
                    or self.page.get_by_role("textbox", name="Usuário", exact=True).count() > 0
                    or "login.pod" in (self.page.url or "").lower()
                ):
                    break
            except Exception:
                pass
            time.sleep(0.5)

        ok = self.verificar_ou_recuperar_sessao()
        if ok:
            self._aguardar_carregamento_erp(timeout_segundos=20.0)
        if ok and self._modal_visivel_aberto(incluir_iframe=True):
            time.sleep(0.6)
            ok = self.verificar_ou_recuperar_sessao()
        return ok

    def _elemento_eh_loading(self, el) -> bool:
        """Identifica os overlays temporários #divLoading e .modal_loading."""
        try:
            qtd = el.locator("#divLoading, .modal_loading").count()
            if isinstance(qtd, int) and qtd > 0:
                return True
        except Exception:
            pass
        try:
            el_id = el.get_attribute("id")
            if isinstance(el_id, str) and el_id == "divLoading":
                return True
            el_cls = el.get_attribute("class")
            if isinstance(el_cls, str) and "modal_loading" in el_cls.split():
                return True
        except Exception:
            pass
        return False

    def _eh_loading_erp_ativo(self) -> bool:
        """Retorna True se #divLoading ou .modal_loading estiver visível bloqueando cliques."""
        if not self.page:
            return False
        try:
            loc_loading = self.page.locator("#divLoading, .modal_loading")
            qtd = loc_loading.count()
            if not isinstance(qtd, int) or qtd <= 0:
                return False
            for idx in range(qtd):
                try:
                    if loc_loading.nth(idx).is_visible() is True:
                        return True
                except Exception:
                    continue
            return False
        except Exception:
            return False

    def _aguardar_carregamento_erp(self, timeout_segundos: float = 20.0) -> bool:
        """Aguarda os overlays #divLoading e .modal_loading desaparecerem antes de clicar na tela Rec_1020."""
        if not self.page:
            return True
        inicio = time.monotonic()
        while (time.monotonic() - inicio) < timeout_segundos:
            if not self._eh_loading_erp_ativo():
                return True
            time.sleep(0.4)
        return not self._eh_loading_erp_ativo()

    def _garantir_sem_loading_ou_recarregar(self, timeout_segundos: float = 20.0) -> bool:
        """
        Aguarda #divLoading/.modal_loading sumir; se continuar travado além do timeout,
        recarrega e reautentica a tela Rec_1020 para destravar o ERP. Retorna True se houve reload.
        """
        if self._aguardar_carregamento_erp(timeout_segundos=timeout_segundos):
            return False
        print("[ERP - Auto-Recuperação] Loading (.modal_loading/#divLoading) travado na tela; recarregando Rec_1020...")
        try:
            self._recarregar_e_reautenticar()
        except Exception as err_rec:
            print(f"[ERP - Auto-Recuperação] Aviso ao recarregar após loading travado: {err_rec}")
        return True

    def _garantir_campo_nota_visivel(self):
        """
        Garante que o campo 'Número nota fiscal' esteja visível, aguardando eventual
        #divLoading/.modal_loading e desbloqueando autenticação secundária ou modal residual antes de clicar em 'Filtros Avançados'.
        """
        self._garantir_sem_loading_ou_recarregar(timeout_segundos=20.0)
        campo_nota = self._obter_campo_nota()
        precisa_abrir_filtros = (campo_nota.count() == 0)
        if not precisa_abrir_filtros:
            try:
                precisa_abrir_filtros = not campo_nota.first.is_visible()
            except Exception:
                precisa_abrir_filtros = True
        if not precisa_abrir_filtros:
            return campo_nota

        for tentativa in range(2):
            self._garantir_sem_loading_ou_recarregar(timeout_segundos=20.0)
            try:
                if self.page.get_by_role("textbox", name="Usuário*").count() > 0:
                    self.verificar_ou_recuperar_sessao()
                elif self._modal_visivel_aberto(incluir_iframe=True):
                    self._fechar_iframe_ou_sair()
                    self._aguardar_carregamento_erp(timeout_segundos=15.0)
                    if self._modal_visivel_aberto(incluir_iframe=True):
                        self._recarregar_e_reautenticar()
            except Exception:
                pass

            filtros = self.page.get_by_text("Filtros Avançados")
            if filtros.count() > 0:
                try:
                    self._garantir_sem_loading_ou_recarregar(timeout_segundos=20.0)
                    filtros.first.click(timeout=10000)
                    time.sleep(0.5)
                    break
                except Exception:
                    if tentativa == 0:
                        if self.page.get_by_role("textbox", name="Usuário*").count() > 0:
                            self.verificar_ou_recuperar_sessao()
                        elif self._eh_loading_erp_ativo():
                            self._garantir_sem_loading_ou_recarregar(timeout_segundos=20.0)
                        else:
                            self._recarregar_e_reautenticar()
                    else:
                        raise

        return self._obter_campo_nota()

    def _limpar_filtros_tela(self) -> None:
        """Clica no botão 'Limpar [F5]' na tela Rec_1020 e aguarda eventual carregamento AJAX."""
        try:
            self._aguardar_carregamento_erp(timeout_segundos=10.0)
            btn_limpar = self.page.get_by_role("button", name="Limpar [F5]")
            if btn_limpar.count() == 0:
                btn_limpar = self.page.locator("button:has-text('Limpar [F5]'), input[value*='Limpar']")
            if btn_limpar.count() > 0 and btn_limpar.first.is_visible():
                btn_limpar.first.click(timeout=3000)
                time.sleep(0.4)
                self._aguardar_carregamento_erp(timeout_segundos=15.0)
        except Exception:
            pass

    def _modal_visivel_aberto(self, incluir_iframe: bool = True) -> bool:
        """Verifica se há modal_overlay, modal_container ou iframe realmente visível (ignora #divLoading)."""
        try:
            seletor = "div.modal_overlay, div.modal_container, iframe" if incluir_iframe else "div.modal_overlay, div.modal_container"
            itens = self.page.locator(seletor)
            qtd = itens.count()
            if qtd == 0:
                return False
            for idx in range(qtd):
                try:
                    el = itens.nth(idx)
                    if el.is_visible():
                        if self._elemento_eh_loading(el):
                            continue
                        box = el.bounding_box()
                        if box and box.get("width", 0) > 10 and box.get("height", 0) > 10:
                            return True
                except Exception:
                    continue
            return False
        except Exception:
            return False

    def _encontrar_e_clicar_continuar(self, apenas_verificar: bool = False) -> bool:
        """
        Localiza (e opcionalmente clica) no botão 'Continuar [F2]' em iframes (via Playwright
        ou contentDocument) ou na página principal. Retorna True se encontrado/clicado.
        """
        seletor_cont = (
            "button:has-text('Continuar'), "
            "input[type='button'][value*='Continuar'], "
            "input[type='submit'][value*='Continuar']"
        )

        def _tentar_escopo(escopo) -> bool:
            try:
                cand = escopo.get_by_role("button", name=re.compile(r"Continuar", re.IGNORECASE))
                if cand.count() == 0:
                    cand = escopo.locator(seletor_cont)
                for idx in range(cand.count()):
                    btn = cand.nth(idx)
                    if btn.is_visible():
                        if apenas_verificar:
                            return True
                        btn.scroll_into_view_if_needed()
                        btn.click(timeout=10000)
                        return True
            except Exception:
                pass
            return False

        # 1. Tenta via frame_locator de todos os iframes (do topo para baixo)
        try:
            qtd_ifr = self.page.locator("iframe").count()
            for idx_f in range(qtd_ifr - 1, -1, -1):
                if _tentar_escopo(self.page.frame_locator("iframe").nth(idx_f)):
                    return True
        except Exception:
            pass

        # 2. Tenta via page.frames (inclui subframes aninhados)
        try:
            frames = list(self.page.frames or [])
            for f in reversed(frames[1:]):
                if _tentar_escopo(f):
                    return True
        except Exception:
            pass

        # 3. Tenta direto na página principal (modais sem iframe)
        if _tentar_escopo(self.page):
            return True

        # 4. Fallback direto via contentDocument (mesma origem) para botões que o role ARIA não capturou
        try:
            achou_dom = self.page.evaluate("""(apenasVerificar) => {
                function varrer(doc) {
                    if (!doc) return false;
                    const ifrs = doc.querySelectorAll('iframe');
                    for (let i = ifrs.length - 1; i >= 0; i--) {
                        try {
                            if (ifrs[i].contentDocument && varrer(ifrs[i].contentDocument)) return true;
                        } catch (e) {}
                    }
                    const btns = doc.querySelectorAll('button, input[type=button], input[type=submit]');
                    for (const b of btns) {
                        const r = b.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) continue;
                        const txt = ((b.innerText || b.value || '') + '').trim().toLowerCase();
                        if (txt.includes('continuar')) {
                            if (!apenasVerificar) b.click();
                            return true;
                        }
                    }
                    return false;
                }
                return varrer(document);
            }""", apenas_verificar)
            if achou_dom is True:
                return True
        except Exception:
            pass

        return False

    def _listar_botoes_visiveis_iframes(self) -> list:
        """Retorna lista de rótulos dos botões visíveis nos iframes abertos."""
        try:
            res = self.page.evaluate("""() => {
                const res = [];
                function varrer(doc) {
                    if (!doc) return;
                    doc.querySelectorAll('iframe').forEach(ifr => {
                        try {
                            if (ifr.contentDocument) varrer(ifr.contentDocument);
                        } catch (e) {}
                    });
                    doc.querySelectorAll('button, input[type=button], input[type=submit]').forEach(b => {
                        const r = b.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0) {
                            res.push((b.innerText || b.value || '').trim());
                        }
                    });
                }
                document.querySelectorAll('iframe').forEach(ifr => {
                    try {
                        if (ifr.contentDocument) varrer(ifr.contentDocument);
                    } catch (e) {}
                });
                return res.filter(Boolean);
            }""")
            return res if isinstance(res, list) else []
        except Exception:
            return []

    def _fechar_iframe_ou_sair(self) -> None:
        """Fecha qualquer modal/iframe aberto (Sair, Fechar, Voltar, Cancelar, OK, Esc ou Continuar do Resumo)."""
        try:
            seletores_prioritarios = (
                "button:has-text('Sair'), input[type='button'][value*='Sair'], "
                "button:has-text('Fechar'), input[type='button'][value*='Fechar'], "
                "button:has-text('Close'), button[aria-label='Close']"
            )
            seletores_secundarios = (
                "button:has-text('Voltar'), input[type='button'][value*='Voltar'], "
                "button:has-text('Cancelar'), input[type='button'][value*='Cancelar'], "
                "button:has-text('OK'), input[type='button'][value='OK']"
            )

            def _clicar_visiveis_no_escopo(escopo, seletor: str) -> bool:
                """Tenta cada botão realmente visível (bounding_box > 0) até o modal sumir."""
                btns = escopo.locator(seletor)
                for b_idx in range(btns.count()):
                    if not self._modal_visivel_aberto(incluir_iframe=True):
                        return True
                    try:
                        cand = btns.nth(b_idx)
                        if not cand.is_visible():
                            continue
                        cand.scroll_into_view_if_needed()
                        box = cand.bounding_box()
                        if not box or box["width"] <= 0 or box["height"] <= 0:
                            continue
                        cand.click(timeout=3000)
                        time.sleep(0.8)
                        if not self._modal_visivel_aberto(incluir_iframe=True):
                            return True
                    except Exception:
                        continue
                return not self._modal_visivel_aberto(incluir_iframe=True)

            # Executa até 2 rodadas para fechar modais empilhados (ex: Contas a Pagar + Resumo)
            for _ in range(2):
                if not self._modal_visivel_aberto(incluir_iframe=True) and self.page.get_by_role("button", name="Sair [Esc]").count() == 0:
                    break

                # 1. Tenta fechar por dentro de todos os iframes abertos
                total_iframes = self.page.locator("iframe").count()
                for idx in range(total_iframes - 1, -1, -1):
                    try:
                        frame = self.page.frame_locator("iframe").nth(idx)
                        try:
                            frame.locator("body").evaluate("el => window.scrollTo(0, document.body.scrollHeight)")
                        except Exception:
                            pass

                        if _clicar_visiveis_no_escopo(frame, seletores_prioritarios):
                            continue
                        if _clicar_visiveis_no_escopo(frame, seletores_secundarios):
                            continue

                        # Se o modal ainda estiver aberto, tenta Escape diretamente dentro do iframe
                        if self._modal_visivel_aberto(incluir_iframe=True):
                            try:
                                frame.locator("body").press("Escape")
                                time.sleep(0.6)
                            except Exception:
                                pass
                    except Exception:
                        pass

                # 2. Tenta fechar pelo botão visível do container do modal
                if self._modal_visivel_aberto(incluir_iframe=True):
                    _clicar_visiveis_no_escopo(
                        self.page,
                        "div.modal_container button:has-text('Sair'), div.modal_container button:has-text('Fechar'), "
                        "div.modal_container button:has-text('Close'), div.modal_container button[aria-label='Close'], "
                        "div.modal_container button:has-text('×'), "
                        "div.modal_container a:has-text('Close'), div.modal_container span:has-text('Close'), "
                        "div.modal_container a:has-text('×'), div.modal_container span:has-text('×'), "
                        "div.modal_container [class*='close'], div.modal_container input[value*='Sair'], "
                        "div.modal_container input[value*='Fechar'], div.modal_container .modal_close, "
                        "div.modal_container a[title*='Fechar'], div.modal_container span[title*='Fechar']",
                    )

                # 3. Tenta botão 'Sair [Esc]' na própria página
                if self._modal_visivel_aberto(incluir_iframe=True) or self.page.get_by_role("button", name="Sair [Esc]").count() > 0:
                    try:
                        btn_sair = self.page.get_by_role("button", name="Sair [Esc]")
                        for s_idx in range(btn_sair.count()):
                            try:
                                cand_s = btn_sair.nth(s_idx)
                                if cand_s.is_visible():
                                    cand_s.click(timeout=3000)
                                    time.sleep(0.8)
                                    if not self._modal_visivel_aberto(incluir_iframe=True):
                                        break
                            except Exception:
                                continue
                    except Exception:
                        pass

                # 4. Último recurso: tecla Escape na página se o modal ainda persistir
                if self._modal_visivel_aberto(incluir_iframe=True):
                    self.page.keyboard.press("Escape")
                    time.sleep(0.6)

                # 5. Se for exatamente a tela 'Resumo da Importação' (F6 + Continuar [F2], sem Sair), dispensa via Continuar [F2]
                if self._modal_visivel_aberto(incluir_iframe=True):
                    botoes = self._listar_botoes_visiveis_iframes()
                    tem_f6 = any("RESUMO DA IMPORTA" in b.upper() for b in botoes)
                    tem_cont = any("CONTINUAR" in b.upper() for b in botoes)
                    if tem_f6 and tem_cont and self._encontrar_e_clicar_continuar(apenas_verificar=False):
                        time.sleep(1.0)
                        if not self._modal_visivel_aberto(incluir_iframe=True):
                            break

            if self._modal_visivel_aberto(incluir_iframe=True):
                botoes_visiveis = self._listar_botoes_visiveis_iframes()
                if botoes_visiveis:
                    print(f"[ERP - Aviso] Modal ainda aberto. Botões visíveis no iframe: {botoes_visiveis}")
        except Exception:
            pass

    def _preencher_filtro_nota(self, campo_nota, numero_nota: str) -> bool:
        """Preenche o filtro de NF com fallback automático removendo zeros à esquerda (ex: 012933270 -> 12933270)."""
        num_str = str(numero_nota).strip()
        num_sem_zero = num_str.lstrip("0") or num_str

        if self._garantir_sem_loading_ou_recarregar(timeout_segundos=20.0):
            campo_nota = self._garantir_campo_nota_visivel()

        try:
            campo_nota.first.click()
        except Exception as err_click:
            if self._eh_loading_erp_ativo() or "intercepts pointer events" in str(err_click).lower():
                self._recarregar_e_reautenticar()
                campo_nota = self._garantir_campo_nota_visivel()
                campo_nota.first.click()
            else:
                raise
        campo_nota.first.fill(num_str)
        campo_nota.first.press("Enter")
        time.sleep(1.2)

        apareceu = self._nota_apareceu_na_lista_filtro(num_str)
        if not apareceu:
            time.sleep(1.2)
            apareceu = self._nota_apareceu_na_lista_filtro(num_str)

        if not apareceu and num_sem_zero != num_str:
            print(f"[ERP] Nota {num_str} não listada com zero à esquerda; tentando '{num_sem_zero}'...")
            try:
                campo_nota.first.fill("")
            except Exception:
                pass
            campo_nota.first.click()
            campo_nota.first.fill(num_sem_zero)
            campo_nota.first.press("Enter")
            time.sleep(1.2)
            apareceu = self._nota_apareceu_na_lista_filtro(num_sem_zero)
            if not apareceu:
                time.sleep(1.2)
                apareceu = self._nota_apareceu_na_lista_filtro(num_sem_zero)

        return apareceu

    def _nota_apareceu_na_lista_filtro(self, numero_nota: str) -> bool:
        """
        Verifica se após digitar a nota e pressionar Enter, ela foi adicionada
        na caixa/lista de seleção logo abaixo do campo 'Número nota fiscal' (ex: '1 - 7484959').
        Aceita tanto com quanto sem zeros à esquerda.
        """
        try:
            num_limpo = str(numero_nota).strip()
            num_sem_zero = num_limpo.lstrip("0") or num_limpo
            num_regex = rf"0*{re.escape(num_sem_zero)}"
            padrao = re.compile(rf"(?:^|\s|-){num_regex}(?:\s|$)")

            # 1. Verifica opções de <select> (comum no SGFPOD/WebSpeed)
            opcoes = self.page.locator("select option, [role='option'], [role='listbox'] li")
            for i in range(opcoes.count()):
                txt = opcoes.nth(i).inner_text().strip()
                if padrao.search(txt):
                    return True

            # 2. Fallback caso o componente use uma div/lista customizada com o padrão "1 - <nota>"
            itens_custom = self.page.get_by_text(re.compile(rf"^\s*\d+\s*-\s*{num_regex}\s*$"))
            if itens_custom.count() > 0:
                return True

            return False
        except Exception:
            # Em caso de falha na leitura do DOM, não bloqueia o fluxo normal
            return True

    def _coletar_textos_tela_e_iframes(self) -> str:
        """
        Agrega texto visível de todos os iframes e frames (priorizando modais/iframes internos
        à frente do menu principal via contentDocument + page.frames), incluindo <textarea>.
        """
        partes = []

        # 1. Leitura recursiva via contentDocument (mesma origem) — enxerga iframes mesmo quando page.frames falha
        try:
            textos_dom = self.page.evaluate("""() => {
                const iframesOut = [];
                function extrairDoc(doc) {
                    const out = [];
                    if (doc && doc.body && doc.body.innerText) out.push(doc.body.innerText);
                    if (doc) {
                        doc.querySelectorAll('textarea').forEach(el => {
                            if (el.value && el.value.trim()) out.push(el.value.trim());
                        });
                    }
                    return out.join('\\n').trim();
                }
                function varrerIframes(doc) {
                    if (!doc) return;
                    const ifrs = doc.querySelectorAll('iframe');
                    for (let i = ifrs.length - 1; i >= 0; i--) {
                        try {
                            const idoc = ifrs[i].contentDocument;
                            if (idoc) {
                                varrerIframes(idoc);
                                const t = extrairDoc(idoc);
                                if (t) iframesOut.push(t);
                            }
                        } catch (e) {}
                    }
                }
                varrerIframes(document);
                const principal = extrairDoc(document);
                if (principal) iframesOut.push(principal);
                return iframesOut;
            }""")
            if isinstance(textos_dom, list):
                for t in textos_dom:
                    if isinstance(t, str) and t.strip() and t.strip() not in partes:
                        partes.append(t.strip())
        except Exception:
            pass

        # 2. Complementa com self.page.frames (cobre frames cross-origin e mocks)
        try:
            frames = list(self.page.frames or [])
            if frames:
                ordenados = list(reversed(frames[1:])) + [frames[0]]
                for f in ordenados:
                    try:
                        txt = f.evaluate("""() => {
                            const out = [];
                            if (document.body && document.body.innerText) out.push(document.body.innerText);
                            document.querySelectorAll('textarea').forEach(el => {
                                if (el.value && el.value.trim()) out.push(el.value.trim());
                            });
                            return out.join('\\n');
                        }""")
                        if isinstance(txt, str) and txt.strip() and txt.strip() not in partes:
                            partes.append(txt.strip())
                    except Exception:
                        continue
        except Exception:
            pass

        if not partes:
            try:
                total_iframes = self.page.locator("iframe").count()
                for idx_f in range(total_iframes - 1, -1, -1):
                    try:
                        frame = self.page.frame_locator("iframe").nth(idx_f)
                        if frame.locator("body").count() > 0:
                            partes.append(frame.locator("body").inner_text(timeout=1500))
                    except Exception:
                        continue
            except Exception:
                pass
            try:
                partes.append(self.page.inner_text("body"))
            except Exception:
                pass

        if self.dialog_mensagem:
            partes.append(f"ALERTA_DIALOG: {self.dialog_mensagem}")
        return "\n".join(partes)

    def _inspecionar_estado_importacao(self, max_tentativas: int = 10, espera_s: float = 0.8) -> Dict[str, Any]:
        """Faz polling dos frames abertos detectando confirmação, Cad_0160 ou rejeição no resumo."""
        frases_erro_especificas = (
            "NÃO PODE SER ENCONTRADO NO CADASTRO DE PRODUTOS",
            "NAO PODE SER ENCONTRADO NO CADASTRO DE PRODUTOS",
            "NÃO ENCONTRADO NO CADASTRO DE PRODUTOS",
            "NAO ENCONTRADO NO CADASTRO DE PRODUTOS",
        )
        estado = {
            "texto": "",
            "importacao_confirmada": False,
            "cad0160_detectado": False,
            "ms_lote_detectado": False,
            "resumo_rejeitou": False,
            "erro_produto_detectado": False,
        }

        for tentativa in range(max_tentativas):
            texto_completo = self._coletar_textos_tela_e_iframes().upper()
            importacao_confirmada = bool(
                re.search(r"NOTAS\s+IMPORTADAS\s*:?\s*[1-9]\d*\b", texto_completo)
                or re.search(r"TOTAL\s+(?:DE\s+)?(?:NOTAS\s+)?IMPORTADAS\s*:?\s*[1-9]\d*\b", texto_completo)
            )
            ms_lote_detectado = self._texto_indica_ms_lote(texto_completo)
            cad0160_detectado = self._texto_indica_contas_a_pagar(texto_completo)
            resumo_rejeitou = bool(
                re.search(r"NOTAS\s+N[ÃA]O\s+IMPORTADAS\s*:?\s*[1-9]\d*\b", texto_completo)
                and re.search(r"NOTAS\s+IMPORTADAS\s*:?\s*0\b", texto_completo)
            )
            erro_produto_detectado = any(ind in texto_completo for ind in frases_erro_especificas)

            estado = {
                "texto": texto_completo,
                "importacao_confirmada": importacao_confirmada,
                "cad0160_detectado": cad0160_detectado,
                "ms_lote_detectado": ms_lote_detectado,
                "resumo_rejeitou": resumo_rejeitou,
                "erro_produto_detectado": erro_produto_detectado,
            }
            if ms_lote_detectado or importacao_confirmada or cad0160_detectado or erro_produto_detectado or resumo_rejeitou:
                break
            if tentativa < max_tentativas - 1:
                time.sleep(espera_s)

        return estado

    def _abortar_importacao_controlado(self) -> None:
        """
        Clica em 'Abortar importação [Esc]' na tela 'Registros MS/Lote novos ou inválidos [Cad_0160]'
        para cancelar a importação automática sem finalizar e retornar limpo à tela Rec_1020.
        """
        clicou = False
        seletor_abortar = (
            "button:has-text('Abortar'), "
            "input[type='button'][value*='Abortar'], "
            "input[type='submit'][value*='Abortar']"
        )

        try:
            # 1. Tenta localizar o botão 'Abortar importação [Esc]' dentro dos iframes (do topo para baixo)
            total_iframes = self.page.locator("iframe").count()
            for idx in range(total_iframes - 1, -1, -1):
                try:
                    frame = self.page.frame_locator("iframe").nth(idx)
                    btn = frame.get_by_role("button", name=re.compile(r"Abortar\s+importa", re.IGNORECASE))
                    if btn.count() == 0:
                        btn = frame.locator(seletor_abortar)
                    for b_idx in range(btn.count()):
                        cand = btn.nth(b_idx)
                        if cand.is_visible():
                            cand.scroll_into_view_if_needed()
                            cand.click(timeout=5000)
                            clicou = True
                            time.sleep(1.2)
                            break
                    if clicou:
                        break
                except Exception:
                    continue

            # 2. Caso o modal de MS/Lote esteja direto na página (fora de iframe)
            if not clicou:
                try:
                    btn_pg = self.page.get_by_role("button", name=re.compile(r"Abortar\s+importa", re.IGNORECASE))
                    if btn_pg.count() == 0:
                        btn_pg = self.page.locator(seletor_abortar)
                    for b_idx in range(btn_pg.count()):
                        cand = btn_pg.nth(b_idx)
                        if cand.is_visible():
                            cand.scroll_into_view_if_needed()
                            cand.click(timeout=5000)
                            clicou = True
                            time.sleep(1.2)
                            break
                except Exception:
                    pass

            # 3. Fallback via Esc apenas se o botão não respondeu e o modal de MS/Lote continuar visível
            if not clicou and self._texto_indica_ms_lote(self._coletar_textos_tela_e_iframes()):
                try:
                    self.page.keyboard.press("Escape")
                    time.sleep(1.0)
                except Exception:
                    pass

            # 4. Fecha eventual modal residual de resumo abaixo do MS/Lote
            if self._modal_visivel_aberto(incluir_iframe=True):
                self._fechar_iframe_ou_sair()

            if self._modal_visivel_aberto(incluir_iframe=True):
                print("[ERP - Aviso] Modal ainda aberto após abortar MS/Lote; recarregando tela Rec_1020...")
                self._recarregar_e_reautenticar()
        except Exception as err_abort:
            print(f"[ERP - Aviso] Erro ao abortar importação de controlado: {err_abort}")

    def _tratar_rejeicao_importacao(
        self, estado: Dict[str, Any], id_unico: str, numero_nota: str, origem_contato: str
    ) -> Optional[Dict[str, Any]]:
        """Classifica e encerra o lançamento se surgir tela MS/Lote (controlado), produto sem cadastro ou rejeição."""
        if estado.get("ms_lote_detectado"):
            detalhe = "Medicamento controlado/antimicrobiano com pendência de MS/Lote (importação abortada para lançamento manual)"
            print(f"[ERP - Controlado / MS] NF {numero_nota}: tela 'Registros MS/Lote novos ou inválidos' detectada. Abortando importação...")
            self._abortar_importacao_controlado()
            return self._marcar_medicamento_controlado(id_unico, numero_nota, origem_contato, detalhe)

        if estado["importacao_confirmada"]:
            return None

        texto_completo = estado["texto"]
        resumo_rejeitou = estado["resumo_rejeitou"]
        erro_produto = estado["erro_produto_detectado"]

        if erro_produto or (resumo_rejeitou and "CADASTRO DE PRODUTOS" in texto_completo):
            detalhe = "Produtos não encontrados no cadastro do ERP (Importação Abortada)"
            match_obs = re.search(r"(NOTA \d+\s*:\s*O ITEM [^\n\r]+)", texto_completo)
            if match_obs:
                detalhe = match_obs.group(1).strip()
            elif "CADASTRO DE PRODUTOS" in texto_completo:
                detalhe = "Existem itens que não foram encontrados no cadastro de produtos."

            print(f"[ERP - Identificado] {detalhe}")
            self._fechar_iframe_ou_sair()
            return self._marcar_produto_sem_cadastro(id_unico, numero_nota, origem_contato, detalhe)

        if resumo_rejeitou:
            obs_match = re.search(r"OBSERVA[ÇC][ÕO]ES DA NOTA SELECIONADA\s*([\s\S]{1,220})", texto_completo)
            motivo_resumo = (
                " ".join(obs_match.group(1).split())[:180]
                if obs_match
                else "Resumo de importação retornou Notas importadas = 0"
            )
            print(f"[ERP - Importação Recusada] {motivo_resumo}")
            self._salvar_screenshot_erro(numero_nota)
            self._fechar_iframe_ou_sair()
            novo_status, _ = registrar_falha_lancamento(id_unico, motivo_resumo, max_tentativas=3)
            if novo_status == "erro":
                registrar_outro_erro(numero_nota, origem_contato, motivo_resumo)
            return {"status": novo_status, "mensagem": motivo_resumo}

        return None

    def _confirmar_nota_importada_no_erp(self, numero_nota: str) -> Optional[bool]:
        """
        Verifica diretamente na grade do ERP se a NF realmente mudou para 'Importadas'.
        Retorna True se estiver em Importadas, False se continuar em Não Importadas, ou None se incerto.
        """
        try:
            self._aguardar_carregamento_erp(timeout_segundos=20.0)
            self._fechar_iframe_ou_sair()
            self._aguardar_carregamento_erp(timeout_segundos=15.0)
            if self._modal_visivel_aberto(incluir_iframe=True):
                self._recarregar_e_reautenticar()

            self._limpar_filtros_tela()
            campo_nota = self._garantir_campo_nota_visivel()

            if campo_nota.count() > 0:
                self._preencher_filtro_nota(campo_nota, numero_nota)

            self._selecionar_filtro("Importadas")
            self.page.get_by_role("button", name="Consultar [F3]").first.click()
            time.sleep(1.5)
            self._aguardar_carregamento_erp(timeout_segundos=20.0)
            em_importadas = self.page.get_by_role("button", name="Submit").count() > 0
            if em_importadas:
                self._limpar_filtros_tela()
                self._selecionar_filtro("Não Importadas")
                return True

            self._selecionar_filtro("Não Importadas")
            self.page.get_by_role("button", name="Consultar [F3]").first.click()
            time.sleep(1.5)
            self._aguardar_carregamento_erp(timeout_segundos=20.0)
            em_nao_importadas = self.page.get_by_role("button", name="Submit").count() > 0
            self._limpar_filtros_tela()

            if em_nao_importadas:
                return False
            return None
        except Exception as err_ver:
            print(f"[ERP - Aviso] Falha ao reconsultar status real da NF {numero_nota}: {err_ver}")
            return None

    def verificar_status_nota_no_erp(
        self,
        numero_nota: str,
        verificar_nao_importadas: bool = True,
    ) -> Optional[str]:
        """
        Consulta na tela Rec_1020 o estado atual da NF:
        - 'importada': consta na aba 'Importadas'
        - 'nao_importada': consta na aba 'Não Importadas' (pronta para lançamento)
        - 'ausente': não encontrada no ERP
        - None: falha técnica/sessão ao consultar
        """
        try:
            if not self.verificar_ou_recuperar_sessao():
                return None

            self._aguardar_carregamento_erp(timeout_segundos=15.0)
            if self._modal_visivel_aberto(incluir_iframe=True):
                self._fechar_iframe_ou_sair()
            self._aguardar_carregamento_erp(timeout_segundos=10.0)
            if self._modal_visivel_aberto(incluir_iframe=True):
                if not self._recarregar_e_reautenticar():
                    return None

            self._limpar_filtros_tela()
            campo_nota = self._garantir_campo_nota_visivel()

            if campo_nota.count() == 0:
                return None

            if not self._preencher_filtro_nota(campo_nota, str(numero_nota).strip()):
                return "ausente"

            self._aguardar_carregamento_erp(timeout_segundos=10.0)
            self._selecionar_filtro("Importadas")
            self.page.get_by_role("button", name="Consultar [F3]").first.click()
            time.sleep(1.5)
            self._aguardar_carregamento_erp(timeout_segundos=15.0)
            if self.page.get_by_role("button", name="Submit").count() > 0:
                return "importada"

            if verificar_nao_importadas:
                self._selecionar_filtro("Não Importadas")
                self.page.get_by_role("button", name="Consultar [F3]").first.click()
                time.sleep(1.5)
                self._aguardar_carregamento_erp(timeout_segundos=15.0)
                if self.page.get_by_role("button", name="Submit").count() > 0:
                    return "nao_importada"

            return "ausente"
        except Exception as err:
            print(f"[ERP - Aviso] Falha ao verificar NF {numero_nota} no ERP: {err}")
            registrar_excecao_log(f"ERP verificar_status_nota_no_erp NF {numero_nota}", err)
            salvar_screenshot_diagnostico(
                self.page,
                f"erp_conferencia_{numero_nota}",
                diretorio=ERROS_PRINTS_DIR,
                rotulo_log="ERP",
            )
            try:
                if self.page and (self._modal_visivel_aberto(incluir_iframe=True) or self._eh_loading_erp_ativo()):
                    self._recarregar_e_reautenticar()
            except Exception:
                pass
            return None
        finally:
            try:
                self._aguardar_carregamento_erp(timeout_segundos=8.0)
                self._selecionar_filtro("Não Importadas")
                self._limpar_filtros_tela()
            except Exception:
                pass

    def verificar_nota_ja_importada(self, numero_nota: str) -> Optional[bool]:
        """
        Consulta na aba 'Importadas' do Rec_1020 se uma nota (ex: que estava em s/ Cadastro)
        já foi cadastrada e lançada manualmente no ERP.
        Retorna True se constar em Importadas, False caso contrário, ou None se o ERP falhar.
        """
        status_erp = self.verificar_status_nota_no_erp(numero_nota, verificar_nao_importadas=False)
        if status_erp is None:
            return None
        return status_erp == "importada"

    def _registrar_falha_segura(
        self,
        id_unico: str,
        numero_nota: str,
        origem_contato: str,
        mensagem_erro: str,
        eh_recheck_duplicidade: bool = False,
        status_original_recheck: str = "lancado",
        max_tentativas: int = 3,
        ja_salvou_print: bool = False,
    ) -> Dict[str, Any]:
        """
        Registra falha técnica respeitando retry automático. Quando for conferência de reenvio
        (verificar_duplicidade), preserva o marker de origem e nunca sobrescreve uma nota já
        lançada com status definitivo de 'erro' se a conferência falhar.
        """
        msg_banco = (
            f"recheck_duplicidade:{status_original_recheck}|{mensagem_erro}"
            if eh_recheck_duplicidade
            else mensagem_erro
        )
        novo_status, tentativa_atual = registrar_falha_lancamento(
            id_unico, msg_banco, max_tentativas=max_tentativas
        )
        if novo_status == "aguardando_retry":
            print(
                f"[ERP - Nova Tentativa {tentativa_atual}/{max_tentativas}] Falha temporária na NF {numero_nota}; "
                f"nova tentativa automática em ~30s."
            )
            return {"status": "aguardando_retry", "mensagem": mensagem_erro}

        if eh_recheck_duplicidade:
            print(
                f"[ERP - Aviso] Conferência da NF {numero_nota} falhou após {tentativa_atual} tentativa(s); "
                f"preservando status original '{status_original_recheck}'."
            )
            atualizar_status_nota(id_unico, status_original_recheck, None)
            return {"status": status_original_recheck, "mensagem": mensagem_erro}

        print(f"[ERP - Erro Definitivo ({tentativa_atual}/{max_tentativas})] {mensagem_erro}")
        if not ja_salvou_print:
            self._salvar_screenshot_erro(numero_nota)
        registrar_outro_erro(numero_nota, origem_contato, mensagem_erro)
        return {"status": "erro", "mensagem": mensagem_erro}

    def _salvar_screenshot_erro(self, numero_nota: str, max_prints: int = 50) -> None:
        """Captura screenshot da tela do ERP no erro definitivo para facilitar diagnóstico."""
        salvar_screenshot_diagnostico(
            self.page,
            identificador=f"nf_{numero_nota}",
            diretorio=ERROS_PRINTS_DIR,
            max_prints=max_prints,
            rotulo_log="ERP",
        )

    def _marcar_duplicidade(self, id_unico: str, numero_nota: str, origem: str, msg: str) -> Dict[str, Any]:
        print(f"[ERP - Duplicidade] {msg}")
        atualizar_status_nota(id_unico, "duplicada_erp", msg)
        registrar_duplicidade(numero_nota, origem, msg)
        return {"status": "duplicada_erp", "mensagem": msg}

    def _marcar_produto_sem_cadastro(self, id_unico: str, numero_nota: str, origem: str, msg: str) -> Dict[str, Any]:
        print(f"[ERP - Produto Sem Cadastro] {msg}")
        atualizar_status_nota(id_unico, "produto_sem_cadastro", msg)
        registrar_produto_sem_cadastro(numero_nota, origem, msg)
        return {"status": "produto_sem_cadastro", "mensagem": msg}

    def _marcar_medicamento_controlado(self, id_unico: str, numero_nota: str, origem: str, msg: str) -> Dict[str, Any]:
        print(f"[ERP - Medicamento Controlado] {msg}")
        atualizar_status_nota(id_unico, "medicamento_controlado", msg)
        registrar_medicamento_controlado(numero_nota, origem, msg)
        return {"status": "medicamento_controlado", "mensagem": msg}

    def _marcar_nota_inexistente(self, id_unico: str, numero_nota: str, origem: str, msg: str) -> Dict[str, Any]:
        print(f"[ERP - Nota Inexistente] {msg}")
        atualizar_status_nota(id_unico, "nota_inexistente", msg)
        registrar_nota_inexistente(numero_nota, origem, msg)
        return {"status": "nota_inexistente", "mensagem": msg}

    def fechar(self) -> None:
        try:
            if self.context:
                self.context.close()
            if self._playwright and not self._external_playwright:
                self._playwright.stop()
        except Exception:
            pass
