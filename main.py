import sys
import time
import argparse
from pathlib import Path
from typing import Any, Dict, List, Tuple
from src.config import (
    MODO_TESTE,
    LIMITE_NOTAS_POR_EXECUCAO,
    INTERVALO_MONITORAMENTO_SEGUNDOS,
)
from src.database import (
    init_db,
    obter_notas_pendentes,
    obter_resumo_estatisticas,
)
from src.whatsapp import WhatsAppMonitor, CHECKPOINT_FILE, obter_mensagem_resposta_grupo
from src.erp import ERPLancador
from src.backup import executar_backup


def zerar_checkpoint_whatsapp() -> bool:
    """Apaga o arquivo de checkpoint para forçar uma nova marcação de marco zero."""
    if CHECKPOINT_FILE.exists():
        try:
            CHECKPOINT_FILE.unlink()
            print("[WhatsApp] Checkpoint zerado com sucesso! Na próxima execução, o histórico antigo será redefinido.")
            return True
        except Exception as e:
            print(f"[WhatsApp] Erro ao zerar checkpoint: {e}")
            return False
    else:
        print("[WhatsApp] Nenhum checkpoint encontrado para zerar.")
        return True


def exibir_banner() -> None:
    print("=" * 65)
    print("      SISTEMA DE CAPTURA E LANÇAMENTO DE NOTAS FISCAIS       ")
    print("=" * 65)
    print(f" Modo de Teste Seguro: {'ATIVADO (headless=False)' if MODO_TESTE else 'DESATIVADO'}")
    print(f" Limite de Lançamentos por Ciclo: {LIMITE_NOTAS_POR_EXECUCAO}")
    print("=" * 65)


def exibir_estatisticas() -> None:
    stats = obter_resumo_estatisticas()
    print("\n" + "-" * 40)
    print(" RESUMO ATUAL DO BANCO DE DADOS LOCAL:")
    print("-" * 40)
    print(f"  • Pendentes:            {stats.get('pendente', 0)}")
    print(f"  • Lançadas com Sucesso: {stats.get('lancado', 0)}")
    print(f"  • Duplicidades no ERP:  {stats.get('duplicada_erp', 0)} (em reports/duplicidades.csv)")
    print(f"  • Produtos s/ Cadastro: {stats.get('produto_sem_cadastro', 0)} (em reports/produtos_sem_cadastro.csv)")
    print(f"  • Controlados / Manual: {stats.get('medicamento_controlado', 0)} (em reports/medicamentos_controlados.csv)")
    print(f"  • Erros / Outros:       {stats.get('erro', 0)} (em reports/outros_erros.csv)")
    print("-" * 40 + "\n")


def etapa_capturar_whatsapp(chats_ignorar: str = None, headless: bool = None, chat_alvo: str = None) -> int:
    """Executa a leitura das mensagens do WhatsApp Web e enfileira novas notas."""
    print("\n>>> ETAPA 1: Captura de Notas no WhatsApp Web")
    with WhatsAppMonitor(headless=headless, chats_ignorar=chats_ignorar, chat_alvo=chat_alvo) as monitor:
        sucesso = monitor.abrir_e_garantir_login()
        if not sucesso:
            print("[WhatsApp] Não foi possível autenticar a sessão do WhatsApp. Pulando etapa.")
            return 0
        total_novas, _ = monitor.ler_mensagens_e_enfileirar()
        return total_novas


def etapa_lancar_erp(
    limite: int = None,
    url: str = None,
    usuario: str = None,
    senha: str = None,
    zap_monitor: WhatsAppMonitor = None,
    numero_alerta: str = None,
) -> Tuple[int, List[Dict[str, Any]]]:
    """
    Executa o lançamento no ERP para notas 'pendente'.
    Executa de forma isolada do WhatsApp para garantir estabilidade do Playwright.
    Retorna a quantidade de notas processadas e a lista de resultados.
    """
    print("\n>>> ETAPA 2: Lançamento de Notas no ERP Web")
    notas_pendentes = obter_notas_pendentes(limite=limite)

    if not notas_pendentes:
        print("[ERP] Nenhuma nota pendente de lançamento na fila.")
        return 0, []

    print(f"[ERP] {len(notas_pendentes)} nota(s) pendente(s) selecionada(s) para lançamento.")

    total_processadas = 0
    resultados: List[Dict[str, Any]] = []

    with ERPLancador(url=url, usuario=usuario, senha=senha) as erp:
        erp.login_e_navegar_para_entrada()

        for nota in notas_pendentes:
            id_unico = nota["id_unico"]
            numero_nota = nota["numero_nota"]
            origem = nota["origem_contato"]

            resultado = erp.lancar_nota(id_unico, numero_nota, origem)
            resultado["origem"] = origem
            resultado["chat_origem"] = nota.get("chat_origem") or origem
            resultado["numero_nota"] = numero_nota
            resultados.append(resultado)
            total_processadas += 1
            if resultado.get("status") == "adiado":
                break

            if MODO_TESTE:
                time.sleep(2)

    return total_processadas, resultados


def etapa_confirmar_whatsapp(resultados: List[Dict[str, Any]], numero_alerta: str = None) -> None:
    """
    Abre o WhatsApp de forma sequencial e isolada para:
    1. Reagir com ✅ nas notas lançadas com sucesso.
    2. Enviar alertas caso haja produtos sem cadastro ou boletos divergentes.
    Nunca roda simultaneamente com o ERP para evitar conflitos de Playwright.
    """
    notas_sucesso = [r for r in resultados if r.get("status") == "lancado"]
    respostas_grupo = [r for r in resultados if obter_mensagem_resposta_grupo(r.get("status", ""))]
    alertas_pendentes: List[str] = []

    if numero_alerta:
        for r in resultados:
            st = r.get("status")
            num = r.get("numero_nota")
            origem = r.get("origem", "")

            if st == "produto_sem_cadastro":
                alertas_pendentes.append(
                    f"⚠️ *Alerta Lançador de Notas*\n"
                    f"A *NF {num}* possui produtos pendentes de cadastro no ERP e não pôde ser importada!\n"
                    f"Origem: {origem}"
                )
            elif st == "medicamento_controlado":
                alertas_pendentes.append(
                    f"💊 *Alerta Medicamento Controlado*\n"
                    f"A *NF {num}* contém medicamento controlado/MS pendente e foi abortada para lançamento manual!\n"
                    f"Origem: {origem}"
                )
            elif st == "nota_inexistente":
                alertas_pendentes.append(
                    f"🔎 *Alerta Nota Inexistente*\n"
                    f"A *NF {num}* não existe no ERP (não apareceu no filtro ao digitar)!\n"
                    f"Origem: {origem}"
                )
            elif st == "erro":
                detalhe = " ".join(str(r.get("mensagem", "Erro inesperado")).split())[:180]
                alertas_pendentes.append(
                    f"❌ *Alerta de Erro no Lançamento*\n"
                    f"A *NF {num}* caiu em Outros Erros!\n"
                    f"Motivo: {detalhe}\n"
                    f"Origem: {origem}"
                )

            fin = r.get("financeiro", {})
            if fin.get("divergencia"):
                dif = fin.get("diferenca", 0.0)
                alertas_pendentes.append(
                    f"💰 *Alerta de Boleto Divergente*\n"
                    f"A *NF {num}* foi lançada, mas o boleto é R$ {dif:.2f} maior que a nota (acima da tolerância de R$ 7,00)!\n"
                    f"Origem: {origem}"
                )

    if not notas_sucesso and not respostas_grupo and not alertas_pendentes:
        return

    print("\n>>> ETAPA 3: Confirmações e Alertas no WhatsApp Web")
    with WhatsAppMonitor() as zap:
        if zap.abrir_e_garantir_login():
            for r in notas_sucesso:
                try:
                    num = r.get("numero_nota")
                    origem = r.get("chat_origem") or r.get("origem")
                    zap.reagir_mensagem_nota_lancada(num, origem_contato=origem)
                except Exception as e:
                    print(f"[WhatsApp] Aviso ao reagir com emoji: {e}")

            for r in respostas_grupo:
                msg_grupo = obter_mensagem_resposta_grupo(r.get("status", ""))
                if not msg_grupo:
                    continue
                try:
                    num = r.get("numero_nota")
                    origem = r.get("chat_origem") or r.get("origem")
                    zap.responder_mensagem_nota(num, msg_grupo, origem_contato=origem)
                except Exception as e:
                    print(f"[WhatsApp] Aviso ao responder no chat sobre NF {r.get('numero_nota')}: {e}")

            for msg in alertas_pendentes:
                try:
                    zap.enviar_alerta(numero_alerta, msg)
                except Exception as e:
                    print(f"[WhatsApp] Aviso ao enviar mensagem de alerta: {e}")


def ciclo_completo(limite_lancamento: int = None, url: str = None, usuario: str = None, senha: str = None, numero_alerta: str = None) -> None:
    """Executa o ciclo padrão: Captura WhatsApp -> Lançamento ERP -> Reações WhatsApp -> Estatísticas -> Backup."""
    etapa_capturar_whatsapp()
    total_proc, resultados = etapa_lancar_erp(limite=limite_lancamento, url=url, usuario=usuario, senha=senha)
    if resultados:
        etapa_confirmar_whatsapp(resultados, numero_alerta=numero_alerta)
    exibir_estatisticas()
    executar_backup()


def main():
    init_db()

    parser = argparse.ArgumentParser(description="Automação de Captura e Lançamento de NF-e.")
    parser.add_argument("--apenas-whatsapp", action="store_true", help="Executa apenas a leitura do WhatsApp.")
    parser.add_argument("--apenas-erp", action="store_true", help="Executa apenas o lançamento no ERP.")
    parser.add_argument("--continuo", action="store_true", help="Executa em loop contínuo.")
    parser.add_argument("--limite", type=int, default=LIMITE_NOTAS_POR_EXECUCAO, help="Limite de notas por ciclo.")
    parser.add_argument("--erp-url", type=str, default=None, help="URL da Central ERP.")
    parser.add_argument("--erp-usuario", type=str, default=None, help="Usuário do ERP.")
    parser.add_argument("--erp-senha", type=str, default=None, help="Senha do ERP.")
    parser.add_argument("--zerar-checkpoint", action="store_true", help="Zera o checkpoint do WhatsApp.")

    args = parser.parse_args()

    if args.zerar_checkpoint:
        zerar_checkpoint_whatsapp()
        return

    exibir_banner()

    if args.apenas_whatsapp:
        etapa_capturar_whatsapp()
        exibir_estatisticas()
        return

    if args.apenas_erp:
        etapa_lancar_erp(limite=args.limite, url=args.erp_url, usuario=args.erp_usuario, senha=args.erp_senha)
        exibir_estatisticas()
        return

    if args.continuo:
        print(f"[Sistema] Modo Contínuo ativado. Intervalo: {INTERVALO_MONITORAMENTO_SEGUNDOS}s.")
        try:
            while True:
                ciclo_completo(limite_lancamento=args.limite, url=args.erp_url, usuario=args.erp_usuario, senha=args.erp_senha)
                print(f"[Sistema] Aguardando {INTERVALO_MONITORAMENTO_SEGUNDOS}s até a próxima checagem...")
                time.sleep(INTERVALO_MONITORAMENTO_SEGUNDOS)
        except KeyboardInterrupt:
            print("\n[Sistema] Execução interrompida.")
        return

    ciclo_completo(limite_lancamento=args.limite, url=args.erp_url, usuario=args.erp_usuario, senha=args.erp_senha)


if __name__ == "__main__":
    main()
