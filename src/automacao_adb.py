import logging
from logging.handlers import RotatingFileHandler
import os
from datetime import datetime
from time import sleep, time

from adb_manipulation import (
    abrir_app_android,
    capturar_cartela_android,
    clicar_atualizar_cartela,
    clicar_por_texto,
    dump_ui_xml,
    encontrar_no_xml,
    escrever_texto_adb,
    existe_texto_na_tela,
    extrair_cartela_xml,
    garantir_conexao_adb,
    parse_bounds,
    swipe_adb,
    tap_adb,
)
from image_read import extrair_cartela_ocr_1440
from config import (
    ADB_DEVICE,
    ANDROID_APP_PACKAGE,
    ARVORE_DECISAO,
    DB_DIR,
    RAG_DIR,
    SS_DIR,
    get_login_credenciais,
)
from database import (
    atualizar_estado_robo,
    limpar_aprovacao_pendente,
    obter_aprovacao_pendente,
    obter_estado_robo,
    registrar_decisao,
    registrar_limite_espera,
    salvar_aprovacao_pendente,
)
from db.rag import SorteioRAG
from telegram_bot import TelegramBot

class _WindowsSafeRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler que evita WinError 32 caso outro processo esteja lendo robo.log."""

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except PermissionError:
            if self.stream:
                self.stream.close()
                self.stream = None  # type: ignore[assignment]
            with open(self.baseFilename, "w", encoding=self.encoding or "utf-8"):
                pass
            if not self.delay:
                self.stream = self._open()


LOG_FILE = os.path.join(DB_DIR, "robo.log")
os.makedirs(DB_DIR, exist_ok=True)
_handlers = [
    logging.StreamHandler(),
    _WindowsSafeRotatingFileHandler(LOG_FILE, maxBytes=1_500_000, backupCount=2, encoding="utf-8"),
]
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s", handlers=_handlers)


class AutomacaoADB:
    def __init__(self, rag_sorteios: SorteioRAG):
        self.target_device = ADB_DEVICE
        self.rag = rag_sorteios
        self.telegram = TelegramBot()
        self.config_ia = ARVORE_DECISAO["CARRINHO"]["PAGAMENTO"]["fluxo"][3]["fluxo"][1]["escolher_numeros_titulo"]["config"]

    def reportar_estado(self, percentual: int, mensagem: str) -> None:
        """Atualiza o estado do robô no SQLite para o Dashboard mostrar o progresso."""
        try:
            atualizar_estado_robo(progresso=percentual, msg_status=mensagem)
            logging.info(f"📊 Progresso: {percentual}% - {mensagem}")
        except Exception as e:
            logging.error(f"Erro ao reportar estado: {e}")

    def carregar_config_dashboard(self):
        return obter_estado_robo()

    def carregar_credenciais(self) -> tuple[str, str]:
        try:
            return get_login_credenciais()
        except Exception as e:
            logging.error(f"❌ Erro ao carregar credenciais: {e}")
            return "", ""

    def dispensar_avisos_iniciais(self, max_tentativas: int = 3) -> int:
        """Fecha quaisquer pop-ups/avisos exibidos ao abrir o aplicativo ou entre telas."""
        fechados = 0
        for _ in range(max_tentativas):
            tree = dump_ui_xml(tentativas=1)
            if tree is None:
                break
            tem_alerta = existe_texto_na_tela(
                ["Ops!", "Autorização negada", "não foi possível", "sessão expirada", "Atenção", "Aviso"],
                tree=tree,
                contem=True,
            )
            if tem_alerta:
                if clicar_por_texto(["Agora não", "Entendi", "OK", "Fechar"], timeout=2, classe="ViewGroup", contem=True, delay_pos=1.2):
                    fechados += 1
                    continue
            if clicar_por_texto(["Agora não", "Entendi", "Pular", "Depois"], timeout=1, contem=True, delay_pos=1.2):
                fechados += 1
                continue
            # Fecha botão 'Fechar' de pop-ups centrais (acima do rodapé do modal) quando não estiver em 'Complete seu pedido'
            if not existe_texto_na_tela("Complete seu pedido", tree=tree, contem=True):
                if clicar_por_texto("Fechar", timeout=1, contem=False, classe="ViewGroup", max_y=2200, delay_pos=1.2):
                    fechados += 1
                    continue
            break
        if fechados > 0:
            logging.info(f"🧹 {fechados} aviso(s) inicial(is) fechado(s).")
        return fechados

    def _verificar_travamento_ou_ram(self, tree) -> bool:
        """Detecta diálogo do sistema de baixa memória RAM / app travado / queda para o launcher."""
        if tree is None:
            return False
        if existe_texto_na_tela(
            [
                "memória",
                "pouca memória",
                "memória insuficiente",
                "low memory",
                "não está respondendo",
                "isn't responding",
                "has stopped",
                "parou",
                "fechar app",
                "close app",
                "valor alterado",
                "feche a aplicação",
                "abra novamente",
            ],
            tree=tree,
            contem=True,
        ):
            return True

        pacotes = {
            el.attrib.get("package", "").strip()
            for el in tree.iter("node")
            if el.attrib.get("package", "").strip()
        }
        if pacotes and ANDROID_APP_PACKAGE not in pacotes:
            return True
        return False

    def _reiniciar_app_por_travamento(self, motivo: str) -> str:
        """Fecha aviso do emulador (OK), encerra o app travado, reabre e reinicia do zero preservando os testes de hoje."""
        from adb_manipulation import _run_adb

        logging.error(f"💥 {motivo} Fechando aviso/app e reiniciando do início (mantendo testes de hoje)...")
        self.reportar_estado(5, f"💥 {motivo} Reiniciando aplicativo...")
        self.telegram.enviar_mensagem(
            f"💥 <b>{motivo}</b>\nFechando aviso do emulador e reiniciando o app do início (contagem de hoje preservada)."
        )
        clicar_por_texto(["OK", "Fechar app", "Close app", "Entendi"], timeout=2, contem=True, delay_pos=1.2)
        _run_adb(["shell", "am", "force-stop", ANDROID_APP_PACKAGE])
        sleep(2.0)
        abrir_app_android()
        sleep(3.0)
        self.dispensar_avisos_iniciais()
        return "REINICIAR_APP"

    def garantir_tela_inicial(self) -> str:
        """
        Verifica em qual tela o app está: 'CARTELA', 'CARRINHO' (Quero 1/2/4) ou 'HOME'.
        Se estiver em outra tela intermediária, tenta voltar para a Home.
        """
        self.dispensar_avisos_iniciais()
        for tentativa in range(5):
            tree = dump_ui_xml()
            if self._verificar_travamento_ou_ram(tree):
                self._reiniciar_app_por_travamento("Baixa memória RAM / app fechado na inicialização.")
                tree = dump_ui_xml()
            if existe_texto_na_tela(["Ops!", "Autorização negada", "não foi possível", "sessão expirada"], tree=tree, contem=True):
                logging.warning("⚠️ Pop-up de erro detectado em garantir_tela_inicial(). Fechando...")
                clicar_por_texto(["Entendi", "OK", "Fechar"], timeout=2, classe="ViewGroup", contem=True, delay_pos=1.5)
                continue
            if existe_texto_na_tela(["Escolher o titulo", "Confirmar e finalizar"], tree=tree, contem=True):
                logging.info("🎴 App já está aberto na tela da cartela! Indo direto para análise...")
                return "CARTELA"
            if existe_texto_na_tela(["Quero 1", "Quero 2", "Outra quantidade"], tree=tree, contem=True):
                logging.info("🛒 App está na tela de seleção de quantidade (Carrinho).")
                return "CARRINHO"
            if existe_texto_na_tela(["Seu saldo", "Olá ", "Acessar conta", "Participe e Concorra"], tree=tree, contem=True):
                return "HOME"
            if clicar_por_texto("Home", timeout=2, contem=False, delay_pos=1.5):
                continue
            logging.info(f"↩️ App fora da Home (tentativa {tentativa + 1}/5). Fechando modal / voltando...")
            if not clicar_por_texto("Fechar", timeout=2, contem=False, classe="ViewGroup", min_y=2000, delay_pos=1.5):
                from adb_manipulation import _run_adb
                _run_adb(["shell", "input", "keyevent", "4"])
                sleep(1.5)
        return "HOME"

    def realizar_login(self) -> bool:
        """Verifica se o usuário já está logado via XML; caso contrário, faz login automático."""
        self.reportar_estado(10, "Verificando login via XML...")
        logging.info("🔐 Verificando estado de login via XML...")

        tree = dump_ui_xml()
        if existe_texto_na_tela(["Seu saldo", "Olá "], tree=tree, contem=True):
            logging.info("✅ Usuário já está logado.")
            self.reportar_estado(25, "Login confirmado. Acessando área de compra...")
            return True

        if not existe_texto_na_tela("Número do CPF", tree=tree, contem=True):
            if not clicar_por_texto("Acessar conta", timeout=10, contem=False, delay_pos=2.5):
                logging.error("❌ Botão 'Acessar conta' não encontrado no XML.")
                return False

        self.reportar_estado(20, "Preenchendo CPF e senha...")
        cpf, senha = self.carregar_credenciais()
        if not cpf or not senha:
            logging.error("❌ CPF/Senha vazios. Configure VALECAP_CPF e VALECAP_SENHA no .env.")
            return False

        if not clicar_por_texto("Número do CPF", timeout=8, classe="EditText", delay_pos=0.8):
            logging.error("❌ Campo CPF não encontrado.")
            return False
        escrever_texto_adb(cpf)

        if not clicar_por_texto("Senha de acesso", timeout=8, classe="EditText", delay_pos=0.8):
            logging.error("❌ Campo Senha não encontrado.")
            return False
        escrever_texto_adb(senha)

        if not clicar_por_texto(["Acessar", "Entrar"], timeout=8, delay_pos=4.0):
            logging.error("❌ Botão 'Acessar' não encontrado.")
            return False

        if existe_texto_na_tela(["Seu saldo", "Olá "], contem=True):
            logging.info("✅ Login realizado com sucesso via XML!")
            self.reportar_estado(30, "Login realizado. Acessando área de compra...")
            return True

        logging.warning("⚠️ Login enviado, mas confirmação 'Seu saldo' não apareceu ainda.")
        return True

    def entrar_area_compra(self) -> bool:
        """Navega da Home para a tela de Carrinho/Compra via XML."""
        self.reportar_estado(35, "Abrindo Participe e Concorra...")
        return clicar_por_texto("Participe e Concorra", timeout=10, delay_pos=2.5)

    def _obter_limites_cards_carrinho(self, tree) -> dict[str, tuple[int, int]]:
        """Retorna os limites verticais (min_y, max_y) dos cards Vale Cap e HiperXCAP, ignorando a barra superior."""
        y_vale = None
        y_hiper = None

        if tree is not None:
            for el in tree.iter("node"):
                txt = el.attrib.get("text", "").strip()
                if not txt:
                    continue
                x1, y1, _, y2, _, _ = parse_bounds(el.attrib.get("bounds", ""))
                if y2 <= y1:
                    continue
                low = txt.lower()
                # Ignora a barra superior centralizada ('Vale Cap' em x1 >= 400) e aceita o título do card (x1 < 400) ou 'Sorteio:'
                if "título vale cap" in low or (low == "vale cap" and x1 < 400):
                    if y_vale is None or y1 < y_vale:
                        y_vale = y1
                elif "sorteio: hiperxcap" in low or (low == "hiperxcap" and x1 < 400):
                    if y_hiper is None or y1 < y_hiper:
                        y_hiper = y1

        if y_vale is not None and y_hiper is not None:
            if y_vale < y_hiper:
                return {"valecap": (y_vale, y_hiper), "hiperxcap": (y_hiper, 2250)}
            return {"hiperxcap": (y_hiper, y_vale), "valecap": (y_vale, 2250)}
        if y_vale is not None:
            return {"valecap": (y_vale, 2250), "hiperxcap": (0, 0)}
        if y_hiper is not None:
            return {"valecap": (0, 0), "hiperxcap": (y_hiper, 2250)}
        return {"valecap": (150, 2250), "hiperxcap": (150, 2250)}

    def _limpar_pre_selecao_cards(self) -> None:
        """Verifica os dois cards (Vale Cap e HiperXCAP) e limpa qualquer quantidade pré-selecionada."""
        tree = dump_ui_xml()
        if tree is None:
            return
        limites = self._obter_limites_cards_carrinho(tree)

        for nome_card, (min_y, max_y) in limites.items():
            if max_y <= min_y:
                continue
            # 1. Verifica botões de limpar/remover/diminuir ('-', 'Limpar', 'Remover', 'Diminuir') dentro do card
            for _ in range(5):
                tree_atual = dump_ui_xml()
                if tree_atual is None:
                    break
                no_limpar = encontrar_no_xml(
                    tree_atual,
                    ["Limpar", "Remover", "Zerar", "Diminuir", "-"],
                    contem=False,
                    min_y=min_y,
                    max_y=max_y,
                )
                if no_limpar is None:
                    break
                _, _, _, _, lx, ly = parse_bounds(no_limpar.attrib.get("bounds", ""))
                rotulo = no_limpar.attrib.get("text") or no_limpar.attrib.get("content-desc") or "-"
                logging.info(f"🧹 Pré-seleção detectada no card '{nome_card}' ('{rotulo}'). Limpando em ({lx}, {ly})...")
                tap_adb(lx, ly, random_offset=0)
                sleep(1.0)

            # 2. Verifica algum nó marcado com selected='true' ou checked='true' dentro do card
            tree_atual = dump_ui_xml()
            if tree_atual is None:
                continue
            abas_nav = {"home", "meus títulos", "carrinho", "ganhadores", "mais"}
            for el in tree_atual.iter("node"):
                if el.attrib.get("selected") == "true" or el.attrib.get("checked") == "true":
                    desc = (el.attrib.get("content-desc") or el.attrib.get("text") or "").strip()
                    if desc.lower() in abas_nav:
                        continue
                    _, y1, _, y2, cx, cy = parse_bounds(el.attrib.get("bounds", ""))
                    if y2 > y1 and min_y <= cy <= max_y:
                        logging.info(f"🧹 Item pré-selecionado no card '{nome_card}' ('{desc or 'item selecionado'}'). Desmarcando em ({cx}, {cy})...")
                        tap_adb(cx, cy, random_offset=0)
                        sleep(1.0)
                        break

        # 3. No app Vale Cap, botões 'Quero X' pré-selecionados ficam preenchidos em azul (RGB ~(0,114,188))
        #    mesmo com selected='false' no XML. Verifica a cor de fundo via screencap se Qtd. selecionada > 0.
        tree_atual = dump_ui_xml()
        qtd_pre = self._extrair_qtd_modal_pedido(tree_atual)
        if qtd_pre and qtd_pre > 0 and tree_atual is not None:
            try:
                from PIL import Image
                from adb_manipulation import capturar_cartela_android

                caminho_img = capturar_cartela_android()
                if caminho_img:
                    img = Image.open(caminho_img).convert("RGB")
                    for el in tree_atual.iter("node"):
                        desc = el.attrib.get("content-desc", "").strip()
                        if desc.startswith("Quero ") and el.attrib.get("clickable") == "true":
                            x1, y1, x2, y2, cx, cy = parse_bounds(el.attrib.get("bounds", ""))
                            if y2 > y1 and 150 <= cy <= 2250:
                                sx = min(x1 + 15, img.width - 1)
                                sy = min(max(cy, 0), img.height - 1)
                                r, _, b = img.getpixel((sx, sy))
                                if r < 50 and b > 140:
                                    logging.info(f"🧹 Botão '{desc}' pré-selecionado em azul em ({cx}, {cy}). Desmarcando...")
                                    tap_adb(cx, cy, random_offset=0)
                                    sleep(1.0)
            except Exception as e:
                logging.debug(f"Aviso ao verificar cor de pré-seleção: {e}")

    def _extrair_qtd_modal_pedido(self, tree) -> int | None:
        """Lê a quantidade exibida em 'Qtd. selecionada' no cabeçalho do modal 'Complete seu pedido'."""
        if tree is None:
            return None
        no_lbl = encontrar_no_xml(tree, "Qtd. selecionada", contem=True)
        if no_lbl is None:
            return None
        _, y1_lbl, _, y2_lbl, _, _ = parse_bounds(no_lbl.attrib.get("bounds", ""))
        for el in tree.iter("node"):
            txt = el.attrib.get("text", "").strip()
            if txt.isdigit():
                _, y1, _, y2, cx, cy = parse_bounds(el.attrib.get("bounds", ""))
                if y2 > y1 and cx < 720 and (y2_lbl - 10) <= cy <= (y2_lbl + 120):
                    return int(txt)
        return None

    def selecionar_quantidade(self, tipo_cap: str = "valecap", qtd: int = 1) -> bool:
        """Limpa pré-seleções dos dois cards, seleciona a quantidade apenas no card alvo e avança."""
        self.reportar_estado(42, "Verificando pré-seleções nos cards...")
        self._limpar_pre_selecao_cards()

        tree = dump_ui_xml()
        limites = self._obter_limites_cards_carrinho(tree) if tree is not None else {"valecap": (0, 2300), "hiperxcap": (0, 2300)}
        chave_card = "hiperxcap" if "hiper" in tipo_cap.lower() else "valecap"
        min_y, max_y = limites[chave_card]

        self.reportar_estado(45, f"Selecionando {qtd} título(s) ({tipo_cap})...")
        if not clicar_por_texto(f"Quero {qtd}", timeout=4, min_y=min_y, max_y=max_y, delay_pos=1.5):
            # Caso o card inferior esteja parcialmente fora da tela, rola para baixo e recalcula os limites
            swipe_adb(720, 1800, 720, 1100, 400)
            sleep(1.2)
            tree = dump_ui_xml()
            limites = self._obter_limites_cards_carrinho(tree) if tree is not None else {"valecap": (150, 2250), "hiperxcap": (150, 2250)}
            min_y, max_y = limites[chave_card]
            if not clicar_por_texto(f"Quero {qtd}", timeout=6, min_y=min_y, max_y=max_y, delay_pos=1.5):
                logging.error(f"❌ Botão 'Quero {qtd}' não encontrado dentro do card '{chave_card}' (y={min_y}..{max_y}).")
                return False

        self.reportar_estado(55, "Avançando para o pedido...")
        if not clicar_por_texto("Continuar", timeout=10, delay_pos=2.5):
            return False

        # Verifica se após clicar em 'Continuar' apareceu aviso (ex.: alteração de valor / erro / sessão)
        tree_modal = dump_ui_xml()
        if tree_modal is not None:
            if existe_texto_na_tela(["valor alterado", "feche a aplicação", "abra novamente"], tree=tree_modal, contem=True):
                logging.warning("⚠️ Aviso pós-Continuar: valor alterado / necessidade de reiniciar o app.")
                clicar_por_texto("Fechar", timeout=2, contem=False, classe="ViewGroup", delay_pos=1.2)
                return self._reiniciar_app_por_travamento("Aviso pós-Continuar (valor alterado / reiniciar app).")

            if existe_texto_na_tela(
                ["Ops!", "Autorização negada", "não foi possível", "sessão expirada", "Atenção", "Aviso"],
                tree=tree_modal,
                contem=True,
            ):
                logging.warning("⚠️ Pop-up de aviso detectado após clicar em 'Continuar'. Fechando...")
                clicar_por_texto(["Entendi", "OK", "Fechar"], timeout=3, classe="ViewGroup", contem=True, delay_pos=1.5)
                return "VOLTOU_TELA_ANTERIOR"

            if not existe_texto_na_tela("Complete seu pedido", tree=tree_modal, contem=True):
                if self.dispensar_avisos_iniciais() > 0:
                    return "VOLTOU_TELA_ANTERIOR"

        # Confirma se o modal 'Complete seu pedido' não somou pré-seleções indesejadas
        qtd_modal = self._extrair_qtd_modal_pedido(tree_modal)
        if qtd_modal is not None and qtd_modal != qtd:
            logging.error(
                f"❌ Quantidade no pedido ({qtd_modal}) difere do solicitado ({qtd}) — "
                "havia pré-seleção ativa em um dos cards. Fechando modal..."
            )
            clicar_por_texto("Fechar", timeout=3, contem=False, classe="ViewGroup", min_y=2000, delay_pos=1.5)
            return False

        return True

    def _rolar_modal_ate_visivel(self, texto: str, contem: bool = True, max_y: int = 2120, max_scrolls: int = 5):
        """Rola o modal 'Complete seu pedido' até que o elemento fique acima do rodapé fixo."""
        for _ in range(max_scrolls):
            tree = dump_ui_xml()
            no = encontrar_no_xml(tree, texto, contem=contem, max_y=max_y)
            if no is not None:
                return no
            swipe_adb(720, 2050, 720, 1650, 400)
            sleep(1.2)
        return None

    def iniciar_por_dashboard(self) -> bool:
        """Orquestra o fluxo completo baseado na configuração gravada pelo Streamlit."""
        config = self.carregar_config_dashboard()
        if not config:
            logging.warning("⚠️ Nenhuma configuração encontrada no Dashboard.")
            return False

        tipo = config.get("tipo", "valecap")
        qtd = int(config.get("quantidade", 1))
        logging.info(f"🎯 Iniciando missão via XML: {tipo} | {qtd} título(s)")

        res_sel = self.selecionar_quantidade(tipo, qtd)
        if res_sel in ("REINICIAR_APP", "VOLTOU_TELA_ANTERIOR"):
            return res_sel
        if not res_sel:
            return False

        return self.analisar_e_escolher_titulos(tipo, qtd)

    def analisar_e_escolher_titulos(self, tipo_jogo: str, qtd_total: int) -> bool:
        """Abre a seção 'Número do titulo', seleciona o produto e analisa cada título via XML + RAG."""
        self.reportar_estado(65, f"Abrindo escolha de títulos ({tipo_jogo})...")

        # 1. Expande 'Número do titulo' SOMENTE se ainda estiver recolhido ('Ver mais' ativo e 'Ver menos' / títulos ausentes)
        tree_atual = dump_ui_xml()
        ja_expandido = existe_texto_na_tela(
            ["Ver menos", "titulo para escolher", "Escolher número"],
            tree=tree_atual,
            contem=True,
        )
        if not ja_expandido:
            no_num = self._rolar_modal_ate_visivel("Número do titulo", contem=True)
            if no_num is None:
                tree_err = dump_ui_xml(tentativas=1)
                if existe_texto_na_tela(["Acesse sua conta", "Número do CPF"], tree=tree_err, contem=True):
                    logging.warning("🔐 Login solicitado ao abrir pedido. Realizando login...")
                    if self.realizar_login():
                        return "VOLTOU_TELA_ANTERIOR"
                if self.dispensar_avisos_iniciais() > 0:
                    return "VOLTOU_TELA_ANTERIOR"
                logging.error("❌ Seção 'Número do titulo' não encontrada no modal.")
                return False

            tree_atual = dump_ui_xml()
            if (
                existe_texto_na_tela("Ver mais", tree=tree_atual, contem=False)
                and not existe_texto_na_tela(["Ver menos", "titulo para escolher"], tree=tree_atual, contem=True)
            ):
                logging.info("🔽 Expandindo dropdown 'Número do titulo' (Ver mais)...")
                _, _, _, _, cx, cy = parse_bounds(no_num.attrib["bounds"])
                tap_adb(cx, cy, random_offset=5)
                sleep(2.0)
        else:
            logging.info("ℹ️ Dropdown 'Número do titulo' já está aberto — mantendo expandido.")

        # 2. Abre o grupo do produto ('Vale Cap, X titulo para escolher') SOMENTE se 'Escolher número' ainda não estiver visível
        tree_atual = dump_ui_xml()
        if not existe_texto_na_tela("Escolher número", tree=tree_atual, contem=True):
            alvo_produto = "titulo para escolher"
            no_prod = self._rolar_modal_ate_visivel(alvo_produto, contem=True)
            if no_prod is None:
                logging.error("❌ Opção 'titulo para escolher' não encontrada.")
                return False

            _, _, _, _, cx, cy = parse_bounds(no_prod.attrib["bounds"])
            tap_adb(cx, cy, random_offset=5)
            sleep(2.0)
        else:
            logging.info("ℹ️ Grupo do título já está expandido ('Escolher número' visível).")

        # 3. Percorre os títulos (1..qtd_total) clicando em 'Escolher número'
        for i in range(1, qtd_total + 1):
            self.reportar_estado(75, f"Abrindo seleção do título {i} de {qtd_total}...")
            abriu_cartela = False
            for tentativa_abrir in range(3):
                # Só tenta fechar/reabrir o modal na última tentativa se os cliques diretos em 'Escolher número' falharem
                if tentativa_abrir == 2:
                    tree_pre = dump_ui_xml()
                    if existe_texto_na_tela("Complete seu pedido", tree=tree_pre, contem=True):
                        logging.warning("🔄 Modal 'Complete seu pedido' não abriu a cartela. Tentando fechar pelo botão inferior 'Fechar'...")
                        clicar_por_texto("Fechar", timeout=3, contem=False, classe="ViewGroup", min_y=2000, delay_pos=1.5)
                        tree_pos_fechar = dump_ui_xml()
                        if not existe_texto_na_tela("Complete seu pedido", tree=tree_pos_fechar, contem=True):
                            clicar_por_texto("Continuar", timeout=5, contem=False, delay_pos=2.5)

                # Garante que 'Ver mais' e 'titulo para escolher' estejam expandidos antes de procurar 'Escolher número'
                tree_check = dump_ui_xml()
                if existe_texto_na_tela("Ver mais", tree=tree_check, contem=False) and not existe_texto_na_tela("Escolher número", tree=tree_check, contem=True):
                    no_vm = encontrar_no_xml(tree_check, "Ver mais", contem=False)
                    if no_vm is not None:
                        _, _, _, _, vx, vy = parse_bounds(no_vm.attrib["bounds"])
                        tap_adb(vx, vy, random_offset=0)
                        sleep(2.0)
                        tree_check = dump_ui_xml()

                if existe_texto_na_tela("titulo para escolher", tree=tree_check, contem=True) and not existe_texto_na_tela("Escolher número", tree=tree_check, contem=True):
                    no_tp = encontrar_no_xml(tree_check, "titulo para escolher", contem=True)
                    if no_tp is not None:
                        _, _, _, _, tx, ty = parse_bounds(no_tp.attrib["bounds"])
                        tap_adb(tx, ty, random_offset=0)
                        sleep(2.0)

                no_escolher = self._rolar_modal_ate_visivel("Escolher número", contem=True)
                if no_escolher is None:
                    logging.error(f"❌ Botão 'Escolher número' não encontrado para o título {i}.")
                    return False

                _, _, _, _, cx, cy = parse_bounds(no_escolher.attrib["bounds"])
                if tentativa_abrir == 1:
                    # Na 2ª tentativa, tenta clicar no centro do card do título sem sair do modal
                    cx = 720
                logging.info(f"🖱️ Clicando em 'Escolher número' ({cx}, {cy}) [tentativa {tentativa_abrir + 1}/3]...")
                tap_adb(cx, cy, random_offset=0)

                # Aguarda confirmar que a tela da cartela realmente abriu
                # (ou saiu de 'Complete seu pedido' exibindo o overlay da mãozinha)
                for _ in range(5):
                    sleep(1.5)
                    tree_pos = dump_ui_xml(tentativas=1)
                    if existe_texto_na_tela(["Escolher o titulo", "Confirmar e finalizar"], tree=tree_pos, contem=True):
                        abriu_cartela = True
                        break
                    if tree_pos is not None and not existe_texto_na_tela("Complete seu pedido", tree=tree_pos, contem=True):
                        # Saiu do modal 'Complete seu pedido' -> provavelmente abriu a cartela com o overlay da mãozinha
                        tap_adb(720, 1600, random_offset=5)
                        sleep(1.0)
                        tree_pos2 = dump_ui_xml(tentativas=1)
                        if existe_texto_na_tela(["Escolher o titulo", "Confirmar e finalizar"], tree=tree_pos2, contem=True):
                            abriu_cartela = True
                            break
                        # Mesmo se o overlay ainda estiver fechando, já saiu de 'Complete seu pedido'
                        abriu_cartela = True
                        break
                if abriu_cartela:
                    break

            if not abriu_cartela:
                logging.error(f"❌ Não foi possível abrir a tela da cartela para o título {i}.")
                return False

            aprovado = self.processar_ciclo_ia(titulo_idx=i, qtd_total=qtd_total)
            if aprovado in ("REINICIAR_FLUXO", "VOLTOU_TELA_ANTERIOR", "REINICIAR_APP"):
                return aprovado
            if not aprovado:
                logging.warning(f"⚠️ Título {i} não foi confirmado.")
                return False

        self._finalizar_pedido_pix()
        return True

    def _finalizar_pedido_pix(self) -> None:
        """No modal 'Complete seu pedido', seleciona Pix, aceita os termos e confirma para gerar o PIX."""
        tree_fim = dump_ui_xml(tentativas=3)
        if tree_fim is None or not existe_texto_na_tela("Complete seu pedido", tree=tree_fim, contem=True):
            return

        logging.info("🧾 Todos os títulos confirmados. Selecionando Pix, aceitando termos e confirmando pedido...")
        self.reportar_estado(92, "🧾 Finalizando pedido e selecionando pagamento via PIX...")

        # Garante forma de pagamento PIX caso ainda não esteja selecionada
        if not existe_texto_na_tela("PIX", tree=tree_fim, contem=False):
            clicar_por_texto("Pix", timeout=3, contem=True, classe="ViewGroup", delay_pos=1.0)
            tree_fim = dump_ui_xml(tentativas=2) or tree_fim

        # Aceita os termos de adesão caso o checkbox ainda esteja visível/desmarcado
        no_li = encontrar_no_xml(tree_fim, "Li e aceito", classe="ViewGroup", contem=True)
        if no_li is not None and no_li.attrib.get("checked") != "true":
            _, _, _, _, lx, ly = parse_bounds(no_li.attrib["bounds"])
            tap_adb(lx, ly, random_offset=0)
            sleep(1.0)

        if clicar_por_texto("Confirmar", timeout=5, contem=False, classe="ViewGroup", delay_pos=3.0):
            self._capturar_e_notificar_pix()
        else:
            logging.warning("⚠️ Botão 'Confirmar' não encontrado em 'Complete seu pedido'.")

    def _capturar_e_notificar_pix(self) -> None:
        """Aguarda a tela 'Pague com Pix', tenta extrair o código via XML/QR e notifica."""
        codigo_pix = ""
        for _ in range(4):
            tree_pix = dump_ui_xml(tentativas=1)
            if tree_pix is not None:
                for el in tree_pix.iter("node"):
                    for attr in ("text", "content-desc"):
                        val_txt = el.attrib.get(attr, "").strip()
                        if val_txt.startswith("000201") and len(val_txt) > 30:
                            codigo_pix = val_txt
                            break
                    if codigo_pix:
                        break
                if existe_texto_na_tela("Pague com Pix", tree=tree_pix, contem=True) or codigo_pix:
                    break
            sleep(1.5)

        if not codigo_pix:
            try:
                import cv2
                ss_path = capturar_cartela_android()
                if ss_path:
                    img = cv2.imread(ss_path)
                    if img is not None:
                        val, _, _ = cv2.QRCodeDetector().detectAndDecode(img)
                        if val:
                            codigo_pix = val.strip()
            except Exception as e:
                logging.debug(f"Aviso ao decodificar QR PIX: {e}")

        if codigo_pix:
            logging.info(f"💠 PIX gerado com sucesso! Código: {codigo_pix}")
            self.reportar_estado(100, "💠 PIX gerado! Código pronto para pagamento.")
            self.telegram.enviar_mensagem(f"💠 <b>PIX gerado para pagamento!</b>\n<code>{codigo_pix}</code>")
        else:
            logging.info("💠 Tela 'Pague com Pix' aberta. Aguardando pagamento manual no aplicativo.")
            self.reportar_estado(100, "💠 Tela 'Pague com Pix' aberta para pagamento manual.")
            self.telegram.enviar_mensagem("💠 <b>Pedido confirmado!</b> Tela <i>Pague com Pix</i> aberta no aplicativo.")

    def _extrair_texto_aviso(self, tree) -> str:
        """Extrai o texto legível do modal de aviso/espera no XML."""
        partes = []
        for el in tree.iter("node"):
            if "TextView" not in el.attrib.get("class", ""):
                continue
            t = el.attrib.get("text", "").strip()
            if t and not (len(t) == 1 and ord(t) > 50000):
                if any(p in t.lower() for p in ("limite", "excedeu", "muitas pessoas", "aguarde", "imprevisto", "minuto", "espera", "tente")):
                    partes.append(t)
        return " | ".join(dict.fromkeys(partes)) or "Aviso de limite/espera"

    def _tratar_avisos_xml(self, tree, cartelas_ate_aviso: int) -> str | bool:
        """
        Detecta pop-ups de aviso no XML:
        - Aviso de excesso/limite ('excedeu', 'limite', 'aguarde'): fecha, registra e retorna 'REINICIAR_FLUXO'
          para voltar ao menu (Home), aguardar a contagem regressiva e ir para garantir_tela_inicial().
        - Aviso de tráfego ('muitas pessoas', 'imprevisto'): fecha o aviso e retorna True para voltar a pesquisar.
        """
        eh_excesso = existe_texto_na_tela(["limite", "excedeu", "aguarde"], tree=tree, contem=True)
        eh_trafego = existe_texto_na_tela(["muitas pessoas", "imprevisto"], tree=tree, contem=True)
        if not eh_excesso and not eh_trafego:
            return False

        texto_aviso = self._extrair_texto_aviso(tree)
        clicar_por_texto(["Entendi", "OK", "Fechar"], timeout=5, contem=True, delay_pos=1.5)

        if eh_trafego and not eh_excesso:
            logging.warning(f"⚠️ Aviso de muitas pessoas comprando ('{texto_aviso}'). Fechando e voltando a pesquisar...")
            self.reportar_estado(78, f"⚠️ Aviso ({texto_aviso}). Retomando pesquisa...")
            return True

        inicio_ts = datetime.now()
        delay_espera = int(self.config_ia.get("delay_bloqueio", 900))

        logging.warning(
            f"⏳ AVISO DE EXCESSO/LIMITE após {cartelas_ate_aviso} cartelas! "
            f"Texto: '{texto_aviso}' | Retornando para a Home..."
        )
        self.reportar_estado(
            80,
            f"⏳ Aviso após {cartelas_ate_aviso} cartelas ({texto_aviso}). Voltando para a Home...",
        )
        self.telegram.enviar_mensagem(
            f"⏳ <b>Aviso de limite/excesso detectado</b> após <b>{cartelas_ate_aviso} cartelas</b>.\n"
            f"Mensagem: <i>{texto_aviso}</i>\nVoltando para a Home e aguardando <b>{delay_espera}s</b>..."
        )

        salvar_log_limite_espera(
            timestamp_aviso=inicio_ts.strftime("%Y-%m-%d %H:%M:%S"),
            cartelas_ate_aviso=cartelas_ate_aviso,
            tempo_espera_s=delay_espera,
            texto_aviso=texto_aviso,
        )
        return "REINICIAR_FLUXO"

    def _detectar_caixa_dezenas_visual(self) -> tuple[list[tuple[int, int]], tuple[int, int]] | None:
        """
        Localiza dinamicamente na imagem (independente de resolução ou modo janela)
        o retângulo azul 'Dezenas' e calcula os 4 campos + botão da lupa.
        """
        try:
            import cv2
            import numpy as np
            from PIL import Image
            from adb_manipulation import capturar_cartela_android

            ss_path = capturar_cartela_android()
            if not ss_path:
                return None
            arr = np.array(Image.open(ss_path).convert("RGB"))
            h_img, w_img, _ = arr.shape
            blue = ((arr[:, :, 0] < 50) & (arr[:, :, 1] > 80) & (arr[:, :, 2] > 150)).astype(np.uint8)
            n_lbl, _, stats, _ = cv2.connectedComponentsWithStats(blue)

            w_min, w_max = max(160, int(w_img * 0.14)), int(w_img * 0.42)
            h_min, h_max = max(55, int(h_img * 0.025)), int(h_img * 0.09)
            for i in range(1, n_lbl):
                x, y, w, h, area = stats[i]
                if w_min <= w <= w_max and h_min <= h <= h_max and area > w * h * 0.4:
                    y_off = int(h * 0.35)
                    roi = arr[y + y_off : y + h, x : x + w]
                    white = ((roi[:, :, 0] > 200) & (roi[:, :, 1] > 200) & (roi[:, :, 2] > 200)).astype(np.uint8)
                    nw, _, wstats, wcentroids = cv2.connectedComponentsWithStats(white)
                    c_min, c_max = max(28, int(h * 0.28)), int(h * 0.75)
                    circs = []
                    for j in range(1, nw):
                        cw, ch = wstats[j][2], wstats[j][3]
                        if c_min <= cw <= c_max and c_min <= ch <= c_max:
                            circs.append((int(x + wcentroids[j][0]), int(y + y_off + wcentroids[j][1])))
                    if len(circs) >= 3:
                        circs.sort(key=lambda pt: pt[0])
                        if len(circs) == 4:
                            campos = circs
                        else:
                            cy_campos = int(y + h * 0.68)
                            campos = [(int(x + w * (0.14 + 0.24 * j)), cy_campos) for j in range(4)]
                        lupa = (int(x + w + w * 0.13), int(y + h * 0.75))
                        return campos, lupa
        except Exception as e:
            logging.debug(f"Aviso na detecção visual da caixa Dezenas: {e}")
        return None

    def _preencher_4_campos_por_coords(self, coords: list[tuple[int, int]], lupa_xy: tuple[int, int], alvo: list[str]) -> None:
        """Preenche os 4 campos de dezena por coordenadas dinâmicas, fecha o teclado e clica na lupa."""
        from adb_manipulation import _run_adb, escrever_texto_adb

        for (cx_campo, cy_campo), dez in zip(coords, alvo):
            tap_adb(cx_campo, cy_campo, random_offset=0)
            sleep(0.25)
            _run_adb(["shell", "input", "keyevent", "123"])
            for _ in range(3):
                _run_adb(["shell", "input", "keyevent", "67"])
            escrever_texto_adb(dez)
            sleep(0.25)

        # Clica diretamente na lupa (fica no topo, acima do teclado) sem enviar ESC para não fechar o modal
        sleep(0.5)
        tap_adb(lupa_xy[0], lupa_xy[1], random_offset=0)
        sleep(2.5)

    def _garantir_aba_dezenas_e_filtro(self, tree, dezenas_4: list[str]) -> str | bool:
        """
        Abre a aba 'Dezenas do titulo' (dispensando eventual overlay antes),
        preenche os 4 campos com dezenas_4 (via XML ou detecção visual dinâmica) e clica na lupa.
        """
        if not dezenas_4 or len(dezenas_4) != 4:
            return False

        alvo = [str(d).strip().zfill(2) for d in dezenas_4]

        def _listar_edits(arvore):
            if arvore is None:
                return []
            eds = [
                el for el in arvore.iter("node")
                if "EditText" in el.attrib.get("class", "") and el.attrib.get("bounds")
            ]
            eds.sort(key=lambda el: parse_bounds(el.attrib["bounds"])[0])
            return eds

        edit_texts = _listar_edits(tree)
        if len(edit_texts) < 4 or not existe_texto_na_tela(["Escolha até 4 dezenas", "Dezenas ("], tree=tree, contem=True):
            # Só usa detecção visual direta antes de clicar na aba se o XML falhou (tree is None)
            # ou já indicar que estamos em 'Dezenas do titulo' (nunca quando XML mostra 'Titulo digital')
            esta_em_titulo_digital = tree is not None and existe_texto_na_tela(
                ["Escolha seu título", "Número do titulo"], tree=tree, contem=True
            )
            if not esta_em_titulo_digital and getattr(self, "_ultimo_filtro_4_visual", None) != alvo:
                det_pre = self._detectar_caixa_dezenas_visual()
                if det_pre is not None:
                    campos_xy, lupa_xy = det_pre
                    logging.info(f"✏️ Caixa 'Dezenas' detectada visualmente {campos_xy}. Preenchendo {alvo}...")
                    self._preencher_4_campos_por_coords(campos_xy, lupa_xy, alvo)
                    self._ultimo_filtro_4_visual = alvo
                    return True

            for tent_aba in range(3):
                logging.info(f"🔢 Alternando para a aba 'Dezenas do titulo' (tentativa {tent_aba + 1}/3)...")
                tree_tab = dump_ui_xml(tentativas=2)
                no_aba = encontrar_no_xml(tree_tab, "Dezenas do titulo", contem=True) if tree_tab is not None else None
                if no_aba is not None:
                    _, y1_aba, _, _, ax_aba, ay_aba = parse_bounds(no_aba.attrib["bounds"])
                    alvo_y = (y1_aba + 32) if tent_aba == 0 else ay_aba
                    tap_adb(ax_aba, alvo_y, random_offset=0)
                    sleep(1.8)
                else:
                    # Dispensa eventual overlay ('mãozinha') no centro da tela
                    tap_adb(720, 950, random_offset=5)
                    sleep(0.8)

                det = self._detectar_caixa_dezenas_visual()
                if det is not None and getattr(self, "_ultimo_filtro_4_visual", None) != alvo:
                    campos_xy, lupa_xy = det
                    logging.info(f"✏️ Caixa 'Dezenas' detectada visualmente após abrir aba. Preenchendo {alvo}...")
                    self._preencher_4_campos_por_coords(campos_xy, lupa_xy, alvo)
                    self._ultimo_filtro_4_visual = alvo
                    return True

                tree = dump_ui_xml(tentativas=2)
                edit_texts = _listar_edits(tree)
                if len(edit_texts) >= 4:
                    break

        if len(edit_texts) < 4:
            if getattr(self, "_ultimo_filtro_4_visual", None) == alvo:
                return False
            logging.warning(f"⚠️ Esperados 4 campos EditText para filtro, encontrados {len(edit_texts)}.")
            return "FALHA_ABA"

        atuais = [el.attrib.get("text", "").strip().zfill(2) for el in edit_texts[:4]]
        alvo = [str(d).strip().zfill(2) for d in dezenas_4]
        if atuais == alvo:
            no_lupa_pendente = encontrar_no_xml(tree, "\ue8b6", contem=False)
            if no_lupa_pendente is not None:
                _, _, _, _, bx, by = parse_bounds(no_lupa_pendente.attrib["bounds"])
                logging.info(f"🔍 Números {alvo} já preenchidos; clicando na lupa Buscar em ({bx}, {by})...")
                tap_adb(bx, by, random_offset=0)
                sleep(2.0)
                return True
            return False

        logging.info(f"✏️ Preenchendo filtro de 4 dezenas: {alvo} (atual={atuais})...")
        no_limpar = encontrar_no_xml(tree, "\ue5cd", contem=False)
        if no_limpar is not None:
            _, _, _, _, lx, ly = parse_bounds(no_limpar.attrib["bounds"])
            tap_adb(lx, ly, random_offset=0)
            sleep(0.6)
            tree_pos = dump_ui_xml()
            if tree_pos is not None:
                edit_texts = [
                    el for el in tree_pos.iter("node")
                    if "EditText" in el.attrib.get("class", "") and el.attrib.get("bounds")
                ]
                edit_texts.sort(key=lambda el: parse_bounds(el.attrib["bounds"])[0])

        from adb_manipulation import _run_adb, escrever_texto_adb
        for el, dez in zip(edit_texts[:4], alvo):
            _, _, _, _, ex, ey = parse_bounds(el.attrib["bounds"])
            tap_adb(ex, ey, random_offset=0)
            sleep(0.25)
            _run_adb(["shell", "input", "keyevent", "123"])
            for _ in range(3):
                _run_adb(["shell", "input", "keyevent", "67"])
            escrever_texto_adb(dez)
            sleep(0.25)

        # Fecha o teclado virtual (ESC) antes de ler o XML para localizar a lupa
        _run_adb(["shell", "input", "keyevent", "111"])
        sleep(0.6)

        tree_pos_fill = dump_ui_xml(tentativas=3)
        no_lupa = encontrar_no_xml(tree_pos_fill, "\ue8b6", contem=False) if tree_pos_fill is not None else None
        if no_lupa is not None:
            _, _, _, _, bx, by = parse_bounds(no_lupa.attrib["bounds"])
            logging.info(f"🔍 Clicando na lupa Buscar em ({bx}, {by})...")
            tap_adb(bx, by, random_offset=0)
        else:
            clicar_atualizar_cartela(tree_pos_fill or tree, duplo_clique=False)
        sleep(2.0)
        return True

    def processar_ciclo_ia(self, titulo_idx: int = 1, qtd_total: int = 1) -> bool:
        """Lê cartelas via XML, avalia com Monte Carlo RAG e troca até aprovar ou o usuário encerrar."""
        self._ultimo_filtro_4_visual = None
        tentativas = 0
        cartelas_ate_aviso = 0
        falhas_seguidas = 0
        repeticoes_seguidas = 0
        ultimo_titulo = None

        logging.info(f"🚀 Iniciando análise de cartelas via XML + Monte Carlo RAG (Título {titulo_idx}/{qtd_total})...")

        while True:
            cfg_atual = self.carregar_config_dashboard()
            if not cfg_atual or cfg_atual.get("status") != "PROCESSANDO":
                logging.info("🛑 Busca encerrada pelo usuário durante a pesquisa de cartelas.")
                return False

            tree = dump_ui_xml()
            if tree is None:
                if cfg_atual.get("modo_busca") == "filtro_4":
                    nums_raw = [p.strip() for p in str(cfg_atual.get("numeros_filtro", "")).split(",") if p.strip()]
                    if len(nums_raw) == 4 and self._garantir_aba_dezenas_e_filtro(None, nums_raw) is True:
                        falhas_seguidas = 0
                        continue
                falhas_seguidas += 1
                if falhas_seguidas > 5:
                    return self._reiniciar_app_por_travamento("Aplicativo travado / sem resposta XML.")
                sleep(1.5)
                continue

            if self._verificar_travamento_ou_ram(tree):
                return self._reiniciar_app_por_travamento("Aviso de baixa memória RAM / aplicativo fechou.")

            # Trata pop-up de erro genérico do app (ex.: 'Ops!', 'Autorização negada!', 'Erro')
            if existe_texto_na_tela(["Ops!", "Autorização negada", "não foi possível", "sessão expirada"], tree=tree, contem=True):
                logging.warning("⚠️ Pop-up de erro detectado no app. Fechando aviso e reavaliando tela...")
                self.reportar_estado(70, "⚠️ Erro detectado no app. Recuperando fluxo...")
                clicar_por_texto(["Entendi", "OK", "Fechar"], timeout=4, contem=True, delay_pos=1.5)
                tree = dump_ui_xml()
                if tree is None:
                    continue

            # Se voltou para o Carrinho, Home ou 'Complete seu pedido', sai do ciclo de leitura para retomar o fluxo
            if existe_texto_na_tela(["Quero 1", "Quero 2", "Outra quantidade"], tree=tree, contem=True):
                logging.warning("🛒 App retornou para a tela do Carrinho. Saindo da leitura de cartela para refazer seleção...")
                return "VOLTOU_TELA_ANTERIOR"

            if existe_texto_na_tela(["Participe e Concorra", "Acessar conta", "Seu saldo"], tree=tree, contem=True):
                logging.warning("🏠 App retornou para a Home/Login. Saindo da leitura de cartela para retomar fluxo...")
                return "VOLTOU_TELA_ANTERIOR"

            if existe_texto_na_tela("Complete seu pedido", tree=tree, contem=True):
                logging.warning("⚠️ Tela voltou para 'Complete seu pedido'. Reiniciando fluxo de seleção...")
                return "VOLTOU_TELA_ANTERIOR"

            aviso_res = self._tratar_avisos_xml(tree, cartelas_ate_aviso)
            if aviso_res == "REINICIAR_FLUXO":
                return "REINICIAR_FLUXO"
            if aviso_res:
                cartelas_ate_aviso = 0
                repeticoes_seguidas = 0
                continue

            # Se estiver no modo 'filtro_4', garante aba 'Dezenas do titulo' e os 4 números preenchidos
            if cfg_atual.get("modo_busca") == "filtro_4":
                nums_raw = [p.strip() for p in str(cfg_atual.get("numeros_filtro", "")).split(",") if p.strip()]
                if len(nums_raw) == 4:
                    res_aba = self._garantir_aba_dezenas_e_filtro(tree, nums_raw)
                    if res_aba == "FALHA_ABA":
                        falhas_seguidas += 1
                        if falhas_seguidas > 3:
                            logging.error("❌ Aba 'Dezenas do titulo' não respondeu (tela possivelmente travada/expirada). Fechando cartela para reabrir...")
                            from adb_manipulation import _run_adb
                            if not clicar_por_texto("\ue313", timeout=2, contem=False, delay_pos=1.5):
                                _run_adb(["shell", "input", "keyevent", "4"])
                                sleep(1.5)
                            return "VOLTOU_TELA_ANTERIOR"
                        sleep(1.5)
                        continue
                    if res_aba is True:
                        continue

            dados_cartela = extrair_cartela_xml(tree)

            # Se o XML veio parcial, mostra quais dezenas leu e tenta mais 2x (2.0s e 1.5s) antes do OCR
            if dados_cartela.get("status") != "sucesso":
                logging.info(
                    f"ℹ️ XML parcial ({len(dados_cartela['dezenas'])} dezenas: {dados_cartela['dezenas']}). "
                    f"Tocando na tela e aguardando 2s para 2ª leitura XML..."
                )
                tap_adb(720, 1600, random_offset=10)
                sleep(2.0)
                tree_retry = dump_ui_xml()
                if tree_retry is not None:
                    if self._tratar_avisos_xml(tree_retry, cartelas_ate_aviso):
                        cartelas_ate_aviso = 0
                        repeticoes_seguidas = 0
                        continue
                    dados_cartela = extrair_cartela_xml(tree_retry)

            if dados_cartela.get("status") != "sucesso":
                logging.info(
                    f"ℹ️ 2ª leitura XML parcial ({len(dados_cartela['dezenas'])} dezenas: {dados_cartela['dezenas']}). "
                    f"Aguardando 1.5s para 3ª leitura XML..."
                )
                sleep(1.5)
                tree_retry2 = dump_ui_xml()
                if tree_retry2 is not None:
                    if self._tratar_avisos_xml(tree_retry2, cartelas_ate_aviso):
                        cartelas_ate_aviso = 0
                        repeticoes_seguidas = 0
                        continue
                    dados_cartela = extrair_cartela_xml(tree_retry2)

            # Se ainda assim o XML falhar, usa screencap + OCR 1440x2560 como fallback
            if dados_cartela.get("status") != "sucesso":
                logging.info(
                    f"ℹ️ 3ª leitura XML parcial ({len(dados_cartela['dezenas'])} dezenas: {dados_cartela['dezenas']}). "
                    f"Recorrendo a screencap + OCR..."
                )
                caminho_ss = capturar_cartela_android()
                dados_ocr = extrair_cartela_ocr_1440(caminho_ss)
                if dados_ocr.get("status") == "sucesso":
                    dados_cartela = dados_ocr
                else:
                    falhas_seguidas += 1
                    logging.warning(
                        f"⚠️ Leitura incompleta (XML={dados_cartela.get('dezenas')}, "
                        f"OCR título={dados_ocr.get('titulo')}, OCR dezenas={dados_ocr.get('dezenas')}). Tocando na tela..."
                    )
                    tap_adb(720, 1600, random_offset=10)
                    if falhas_seguidas > 5:
                        return self._reiniciar_app_por_travamento("Falha contínua na leitura da cartela / app travado.")
                    sleep(1.5)
                    continue

            falhas_seguidas = 0

            # Evita reavaliar/regravar a mesma cartela se o botão atualizar ainda estiver carregando ou overlay bloqueou
            if ultimo_titulo is not None and (
                (dados_cartela["titulo"] != "desconhecido" and dados_cartela["titulo"] == ultimo_titulo)
                or (dados_cartela["titulo"] == "desconhecido" and dados_cartela["dezenas"] == locals().get("ultimas_dezenas"))
            ):
                repeticoes_seguidas += 1
                logging.warning(
                    f"🔁 Cartela {ultimo_titulo} repetiu ({repeticoes_seguidas}x). "
                    f"Dispensando mãozinha e clicando em ↻..."
                )
                tap_adb(720, 1600, random_offset=10)
                sleep(0.5)
                if repeticoes_seguidas % 3 == 0:
                    swipe_adb(1300, 990, 140, 990, 600)
                else:
                    clicar_atualizar_cartela(tree)
                sleep(2.5)

                if repeticoes_seguidas >= 6:
                    logging.warning(
                        f"⏸️ Cartela {ultimo_titulo} não troca após {cartelas_ate_aviso} cartelas "
                        f"(possível limite silencioso). Aguardando 30s antes de tentar novamente..."
                    )
                    self.reportar_estado(
                        80,
                        f"⏸️ Travado na cartela {ultimo_titulo} após {cartelas_ate_aviso} cartelas. Aguardando 30s...",
                    )
                    sleep(30)
                    repeticoes_seguidas = 0
                continue

            repeticoes_seguidas = 0
            cartelas_ate_aviso += 1
            ultimo_titulo = dados_cartela["titulo"]
            ultimas_dezenas = dados_cartela["dezenas"]

            # Avalia 1ª Chance; se já bater o corte, aprova direto sem precisar checar a 2ª Chance.
            # Caso contrário, avalia a 2ª Chance e se qualquer uma das duas bater o corte, envia para aprovação.
            dados_para_decisao = dados_cartela
            stats_para_decisao = None
            if self.rag is not None and existe_texto_na_tela("2ª Chance", tree=tree, contem=True):
                cfg_dash = self.carregar_config_dashboard() or {}
                media_corte = float(cfg_dash.get("media_corte", self.config_ia.get("media_corte", 57.80)))

                stats_1 = self.rag.simular_monte_carlo(dezenas_cartela=dados_cartela["dezenas"])
                media_1 = float(stats_1.get("media", 60.0))
                score_1 = float(stats_1.get("weighted_score", 0.0))
                logging.info(
                    f"🎴 Cartela #{cartelas_ate_aviso} (1ª Chance | {ultimo_titulo}): "
                    f"Média RAG={media_1:.2f} | Score={score_1:.1f} | Dezenas={dados_cartela['dezenas']}"
                )

                if media_1 <= media_corte:
                    dados_para_decisao = {**dados_cartela, "titulo": f"{ultimo_titulo} (1ª Chance)"}
                    stats_para_decisao = stats_1
                else:
                    dados_para_decisao = {**dados_cartela, "titulo": f"{ultimo_titulo} (1ª Chance)"}
                    stats_para_decisao = stats_1
                    if clicar_por_texto("2ª Chance", timeout=3, contem=True, delay_pos=1.2):
                        tree_2 = dump_ui_xml()
                        dados_2 = extrair_cartela_xml(tree_2) if tree_2 is not None else {}
                        if dados_2.get("status") == "sucesso":
                            stats_2 = self.rag.simular_monte_carlo(dezenas_cartela=dados_2["dezenas"])
                            media_2 = float(stats_2.get("media", 60.0))
                            score_2 = float(stats_2.get("weighted_score", 0.0))
                            logging.info(
                                f"🎴 Cartela #{cartelas_ate_aviso} (2ª Chance | {dados_2['titulo']}): "
                                f"Média RAG={media_2:.2f} | Score={score_2:.1f} | Dezenas={dados_2['dezenas']}"
                            )
                            logging.info(
                                f"⚖️ Melhor entre 1ª ({media_1:.2f}) e 2ª ({media_2:.2f}) | Corte ≤ {media_corte:.2f}"
                            )
                            if media_2 <= media_corte or media_2 < media_1:
                                salvar_log_decisao(f"{ultimo_titulo} (1ª Chance)", dados_cartela["dezenas"], stats_1, "Rejeitado_IA")
                                dados_para_decisao = {**dados_2, "titulo": f"{dados_2['titulo']} (2ª Chance)"}
                                stats_para_decisao = stats_2
                            else:
                                salvar_log_decisao(f"{dados_2['titulo']} (2ª Chance)", dados_2["dezenas"], stats_2, "Rejeitado_IA")
                        clicar_por_texto("1ª Chance", timeout=3, contem=True, delay_pos=0.8)
            else:
                logging.info(f"🎴 Cartela #{cartelas_ate_aviso} XML: Título={ultimo_titulo} | Dezenas={dados_cartela['dezenas']}")

            self.reportar_estado(
                85,
                f"Analisando cartela #{cartelas_ate_aviso} ({dados_para_decisao['titulo']}) - Título {titulo_idx}/{qtd_total}...",
            )

            decisao = self.gerir_decisao_cartela(dados_para_decisao, stats_precalculado=stats_para_decisao)

            if decisao == "COMPRAR":
                logging.info("🔥 CARTELA APROVADA! Confirmando título via XML...")
                confirmou = False
                for tent_conf in range(3):
                    if clicar_por_texto(
                        ["Confirmar e escolher próximo", "Confirmar e finalizar", "Confirmar"],
                        timeout=4,
                        contem=True,
                        delay_pos=2.5,
                    ):
                        tree_pos = dump_ui_xml(tentativas=1)
                        if existe_texto_na_tela(["imprevisto", "não conseguimos processar"], tree=tree_pos, contem=True):
                            logging.warning("⚠️ Aviso 'Tivemos um imprevisto' ao confirmar título. Fechando e reiniciando fluxo...")
                            clicar_por_texto(["Entendi", "OK"], timeout=4, contem=True, delay_pos=1.5)
                            return "REINICIAR_FLUXO"
                        confirmou = True
                        break
                    logging.warning(f"⚠️ Botão 'Confirmar' não apareceu (tentativa {tent_conf + 1}/3). Dispensando overlay...")
                    tap_adb(720, 950, random_offset=5)
                    sleep(1.0)
                return confirmou

            # Toca antes para limpar a mãozinha, aguarda 1.5s, faz o duplo clique em ↻ (0.5s entre cliques) e aguarda 1.5s
            logging.info(f"👎 Cartela #{cartelas_ate_aviso} ({ultimo_titulo}) descartada. Limpando tela e clicando em ↻...")
            tap_adb(720, 1600, random_offset=10)
            sleep(1.5)
            clicar_atualizar_cartela(tree)
            tentativas += 1
            sleep(1.5)

    def gerir_decisao_cartela(self, dados_cartela: dict, stats_precalculado: dict | None = None) -> str:
        """Executa Monte Carlo ponderado pelo RAG, filtra cartelas frias e consulta o usuário (Streamlit + Telegram)."""
        titulo = dados_cartela.get("titulo", "desconhecido")
        dezenas = dados_cartela.get("dezenas", [])

        try:
            if len(dezenas) != 20:
                return "PROXIMA"

            stats = stats_precalculado if stats_precalculado is not None else self.rag.simular_monte_carlo(dezenas_cartela=dezenas)
            media = stats.get("media", 60.0)
            cfg_dash = self.carregar_config_dashboard() or {}
            media_corte = float(cfg_dash.get("media_corte", self.config_ia.get("media_corte", 57.80)))

            if media > media_corte:
                salvar_log_decisao(titulo, dezenas, stats, "Rejeitado_IA")
                logging.info(f"🚫 Cartela FRIA (Média RAG: {media:.2f} > {media_corte}). Descartando...")
                return "PROXIMA"

            logging.info(
                f"🔥 Cartela BOA encontrada (Título {titulo} | Média RAG: {media:.2f} | "
                f"Score: {stats.get('weighted_score', 0):.1f})! Compra automática acionada!"
            )
            salvar_log_decisao(titulo, dezenas, stats, "Comprado_Auto")
            limpar_aprovacao_pendente()
            self.telegram.enviar_mensagem(
                f"🔥 <b>Cartela aprovada e compra iniciada!</b>\n"
                f"Título: <code>{titulo}</code>\nMédia RAG: <b>{media:.2f}</b> | Score: <b>{stats.get('weighted_score', 0):.1f}</b>"
            )
            return "COMPRAR"

        except Exception as e:
            logging.error(f"❌ Erro crítico na análise da cartela: {e}")
            return "PROXIMA"

    def comunicar_dashboard(self, dados_cartela: dict, stats: dict) -> None:
        salvar_aprovacao_pendente(
            dados_cartela.get("titulo", "desconhecido"),
            dados_cartela.get("dezenas", []),
            stats,
        )


def salvar_log_limite_espera(timestamp_aviso: str, cartelas_ate_aviso: int, tempo_espera_s: int, texto_aviso: str):
    """Registra no SQLite quantas cartelas foram lidas até o aviso de espera e quanto tempo levou."""
    registrar_limite_espera(timestamp_aviso, cartelas_ate_aviso, tempo_espera_s, texto_aviso)


def salvar_log_decisao(id_ref, dezenas, scores, decisao):
    """Registra a decisão da cartela no SQLite."""
    registrar_decisao(
        id_ref,
        dezenas,
        scores.get("pure_score", 0.0),
        scores.get("weighted_score", 0.0),
        decisao,
    )


def limparFotos():
    if not os.path.exists(SS_DIR):
        return False

    for item in os.listdir(SS_DIR):
        if item.lower().endswith((".png", ".xml")):
            try:
                os.remove(os.path.join(SS_DIR, item))
            except Exception as e:
                print(f"Erro ao deletar {item}: {e}")
    return True


def _adquirir_lock_robo():
    """Garante instância única do robô via arquivo de lock exclusivo (db/robo.lock)."""
    lock_path = os.path.join(DB_DIR, "robo.lock")
    try:
        os.makedirs(DB_DIR, exist_ok=True)
        fp = open(lock_path, "a+")
        fp.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
        fp.truncate(0)
        fp.write(str(os.getpid()))
        fp.flush()
        return fp
    except OSError:
        return None


def main():
    _lock_fp = _adquirir_lock_robo()
    if _lock_fp is None:
        logging.warning("⚠️ Já existe outro robô em execução (lock ativo em db/robo.lock). Encerrando instância duplicada.")
        return

    logging.info("🔌 Conectando ao dispositivo Android via ADB (100% XML + segundo plano)...")
    if not garantir_conexao_adb(timeout=120):
        logging.error("❌ Não foi possível conectar ao BlueStacks via ADB.")
        atualizar_estado_robo(status="ERRO", progresso=0, msg_status="Falha na conexão ADB com BlueStacks")
        return

    abrir_app_android()

    try:
        rag_sorteios = SorteioRAG(caminho_base=RAG_DIR)
        avancadas = rag_sorteios.memoria.get("metricas_avancadas", {})
        if rag_sorteios.memoria.get("objetos_sorteio") and "tendencias" not in avancadas:
            rag_sorteios._recalcular_e_salvar()
    except Exception as e:
        logging.error(f"Falha ao iniciar motor RAG local: {e}")
        atualizar_estado_robo(status="ERRO", progresso=0, msg_status=f"Falha ao iniciar RAG: {e}")
        return

    robo = AutomacaoADB(rag_sorteios)
    robo.dispensar_avisos_iniciais()
    logging.info("🚀 Motor de Automação XML pronto e aguardando comando do Dashboard...")

    while True:
        config = robo.carregar_config_dashboard()
        if config is None:
            sleep(1)
            continue

        if config.get("status") == "PROCESSANDO":
            logging.info("⚡ Comando de início detectado pelo Dashboard!")

            while True:
                cfg_loop = robo.carregar_config_dashboard()
                if not cfg_loop or cfg_loop.get("status") != "PROCESSANDO":
                    logging.info("🛑 Execução interrompida pelo usuário.")
                    break

                tela = robo.garantir_tela_inicial()
                if tela == "CARTELA":
                    qtd = int(cfg_loop.get("quantidade", 1))
                    resultado = robo.processar_ciclo_ia(titulo_idx=1, qtd_total=qtd)
                    if resultado is True:
                        robo._finalizar_pedido_pix()
                elif tela == "CARRINHO":
                    resultado = robo.iniciar_por_dashboard()
                else:
                    if robo.realizar_login() and robo.entrar_area_compra():
                        resultado = robo.iniciar_por_dashboard()
                    else:
                        resultado = False

                if resultado == "REINICIAR_APP":
                    logging.info("🔄 Aplicativo reiniciado após travamento/baixa RAM. Retomando rotina do início (preservando testes de hoje)...")
                    sleep(2.0)
                    continue

                if resultado == "VOLTOU_TELA_ANTERIOR":
                    logging.info("🔄 App voltou para tela anterior (Carrinho/Home/Modal). Retomando fluxo sem espera...")
                    sleep(1.5)
                    continue

                if resultado == "REINICIAR_FLUXO":
                    logging.info("🔄 Retornando para a tela inicial (Home) antes da espera de 900s...")
                    for _ in range(5):
                        tree_home = dump_ui_xml()
                        if existe_texto_na_tela(["Participe e Concorra", "Acessar conta"], tree=tree_home, contem=True):
                            break
                        if not clicar_por_texto("Fechar", timeout=2, contem=False, classe="ViewGroup", min_y=2000, delay_pos=1.2):
                            if not clicar_por_texto("Home", timeout=2, contem=False, delay_pos=1.5):
                                from adb_manipulation import _run_adb
                                _run_adb(["shell", "input", "keyevent", "4"])
                                sleep(1.5)

                    delay_espera = int(robo.config_ia.get("delay_bloqueio", 900))
                    t_esp = time()
                    logging.info(f"⏳ Na tela inicial. Aguardando {delay_espera}s ({delay_espera // 60} min) antes de iniciar nova busca...")
                    while True:
                        decorrido = int(time() - t_esp)
                        if decorrido >= delay_espera:
                            break
                        cfg_esp = robo.carregar_config_dashboard()
                        if not cfg_esp or cfg_esp.get("status") != "PROCESSANDO":
                            logging.info("🛑 Busca encerrada pelo usuário durante a espera na Home.")
                            break
                        restante = delay_espera - decorrido
                        robo.reportar_estado(80, f"⏳ Na Home aguardando liberação: {restante}s de {delay_espera}s...")
                        sleep(min(15, restante))

                    cfg_pos = robo.carregar_config_dashboard()
                    if not cfg_pos or cfg_pos.get("status") != "PROCESSANDO":
                        break
                    robo.telegram.enviar_mensagem(f"🔄 <b>900s concluídos na Home!</b> Reiniciando busca...")
                    continue

                logging.info("✅ Missão concluída!")
                break

            atualizar_estado_robo(status="CONCLUIDO", progresso=100, msg_status="Concluído")
            break

        sleep(3)


if __name__ == "__main__":
    main()
