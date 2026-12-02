"""Interface do app de contabilização de rubricas de folha fora do padrão BHub.

Fluxo: dados fixos da empresa (código Domínio + CNPJ, não mudam no processo) ->
upload dos 2 arquivos da empresa -> ir adicionando departamentos ("+ Adicionar
departamento": natureza, Tipo da Integração, e a numeração de histórico/
lançamento DAQUELE departamento) -> tabela de revisão combinada e editável ->
geração e download de EVENTO.txt / INTEGRA.txt / Históricos.txt cobrindo todos
os departamentos adicionados, cada um com sua própria sequência de numeração.

Suporte a múltiplos departamentos no mesmo processo adicionado em 2026-08-21 a
pedido do Robert (era 1 departamento por processo até então — ver app-v1/).

Reconstruído em 2026-08-19 a partir de notas.md — ainda NÃO testado ponta a ponta
num navegador real. Ver tarefas.md.
"""

import io
import time
import zipfile
from pathlib import Path

import pandas as pd
import streamlit as st

import bhub_model
import bhub_model_editor
import build_review
import dominio_export
import empresa_loader
import exportar_revisao
import historico_export
import relatorio_341
from branding import (
    aplicar_tema_bhub,
    cabecalho_bhub,
    cabecalho_sidebar_bhub,
    formatar_tempo,
    secao_sidebar_bhub,
    texto_sidebar_bhub,
)
from dominio_export import gerar_arquivos_dominio
from tratativa import TratativaDepartamento

PASTA_APP = Path(__file__).parent
CAMINHO_PARAMETRIZACAO = PASTA_APP / "dados_bhub" / "[Base 141935 - Padrão 100.000] Parametrização contábil de rubricas.xlsx"
CAMINHO_PLANO_CONTAS_BHUB = PASTA_APP / "dados_bhub" / "Plano de contas padrão - PJ em Geral.xlsx"

st.set_page_config(page_title="Contabilização de Rubricas — BHub", layout="wide")
aplicar_tema_bhub()


def _exigir_senha():
    """Trava simples de acesso pra quando o app estiver hospedado (link
    acessível por qualquer um que o tenha). Só entra em vigor se existir um
    secret "app_password" configurado no ambiente de hospedagem — localmente,
    sem secrets.toml, não pede senha nenhuma. Ver README.md sobre como
    configurar isso no Streamlit Community Cloud."""
    try:
        senha_esperada = st.secrets.get("app_password")
    except Exception:
        senha_esperada = None
    if not senha_esperada:
        return
    if st.session_state.get("autenticado"):
        return

    cabecalho_bhub("Contabilização de Rubricas de Folha")
    st.markdown("#### Acesso restrito")
    senha_digitada = st.text_input("Senha de acesso", type="password", key="campo_senha")
    if senha_digitada:
        if senha_digitada == senha_esperada:
            st.session_state["autenticado"] = True
            st.rerun()
        else:
            st.error("Senha incorreta.")
    st.stop()


_exigir_senha()


@st.cache_resource
def carregar_modelo_bhub():
    return bhub_model.load_bhub_model(CAMINHO_PARAMETRIZACAO, CAMINHO_PLANO_CONTAS_BHUB)


cabecalho_sidebar_bhub()

try:
    modelo = carregar_modelo_bhub()
    modelo_ok = True
except Exception as exc:  # arquivos de referência ausentes/corrompidos
    modelo = None
    modelo_ok = False
    st.sidebar.error(f"Não consegui carregar o modelo BHub: {exc}")

secao_sidebar_bhub("🧭", "Navegação")
modo_app = st.sidebar.radio(
    "O que você quer fazer?",
    options=["contabilizar", "padrao_bhub"],
    format_func=lambda v: (
        "Contabilizar rubricas de uma empresa" if v == "contabilizar"
        else "Consultar/alterar padrão BHub"
    ),
    key="modo_app",
)

if modo_app == "padrao_bhub":
    cabecalho_bhub("Contabilização de Rubricas de Folha")
    bhub_model_editor.pagina_padrao_bhub(
        modelo, modelo_ok, CAMINHO_PARAMETRIZACAO, CAMINHO_PLANO_CONTAS_BHUB,
        carregar_modelo_bhub.clear,
    )
    st.stop()

# Empresa e CNPJ são fixos pro processo inteiro — não mudam entre departamentos,
# por isso vêm primeiro, antes de qualquer informação variável.
secao_sidebar_bhub("🏢", "Empresa")
codigo_empresa = st.sidebar.text_input("Código da empresa no Domínio")
cnpj_empresa = st.sidebar.text_input("CNPJ da empresa")

secao_sidebar_bhub("📁", "Arquivos")
if modelo_ok:
    texto_sidebar_bhub(
        f"Modelo BHub: {len(modelo.plano_contas)} contas, {len(modelo.rubricas)} rubricas. "
        "Envie abaixo os dois arquivos da empresa exportados do Domínio."
    )
arquivo_plano_contas = st.sidebar.file_uploader("Plano de contas da empresa (.xls/.xlsx)", type=["xls", "xlsx"])
arquivo_rubricas = st.sidebar.file_uploader(
    "Relação de rubricas da empresa (.xls/.xlsx) — opcional se você for usar "
    "só o relatório de rubricas não configuradas (seção 2)",
    type=["xls", "xlsx"],
)

cabecalho_bhub("Contabilização de Rubricas de Folha")

if "departamentos" not in st.session_state:
    st.session_state.departamentos = []
if "proximo_id_departamento" not in st.session_state:
    st.session_state.proximo_id_departamento = 1
if "tabela_revisao" not in st.session_state:
    st.session_state.tabela_revisao = None

if not modelo_ok:
    st.stop()

# --- 1. Departamentos a processar -------------------------------------------
st.markdown("### 1. Departamentos a processar")
st.caption(
    "Um mesmo processo pode cobrir mais de um departamento — cada um pode ter "
    "natureza diferente (ou não) e sua própria sequência de histórico/lançamento. "
    "Adicione um por vez com o botão abaixo."
)

with st.form("form_novo_departamento", clear_on_submit=True):
    col1, col2 = st.columns(2)
    with col1:
        natureza_empresa_novo = st.selectbox(
            "Natureza (coluna do modelo BHub a usar)",
            options=bhub_model.NATUREZAS_EMPRESA,
            format_func=lambda v: bhub_model.NATUREZAS_EMPRESA_LABELS[v],
        )
        departamento_novo = st.text_input(
            "Departamento (código gravado no EVENTO/INTEGRA) — opcional",
            help=(
                "Deixe em branco se a empresa não trabalha com departamento no "
                "Domínio — nesse caso, o campo de departamento sai do TXT final "
                "(EVENTO/INTEGRA), não só vazio entre dois \";\"."
            ),
        )
    with col2:
        tipo_integracao_novo = st.selectbox(
            "Tipo da Integração",
            options=sorted(bhub_model.TIPO_INTEGRACAO_LABELS),
            format_func=lambda v: bhub_model.TIPO_INTEGRACAO_LABELS[v],
        )
        ultimo_historico_novo = st.number_input("Último histórico já cadastrado (deste departamento)", min_value=0, step=1)
        ultimo_lancamento_novo = st.number_input("Último lançamento já cadastrado (deste departamento)", min_value=0, step=1)

    grupo_conta_especifico_novo = st.text_input(
        "Grupo específico do plano de contas da empresa (opcional)",
        help=(
            "Deixe em branco pro comportamento padrão (busca a conta equivalente pela "
            "natureza contábil — ativo/passivo/receita/despesa). Preencha só se este "
            "departamento precisar restringir a busca a um grupo/subgrupo específico do "
            "plano de contas DA EMPRESA (ex.: \"Despesas com Frota\") — nesse caso, a busca "
            "passa a considerar só contas dentro desse grupo, em vez de qualquer conta da "
            "mesma natureza. Basta o texto bater com uma PARTE do nome do grupo."
        ),
    )

    if tipo_integracao_novo == 3:
        st.warning(
            "Tipo 3 (Férias) só é habilitado em casos específicos no Domínio — na "
            "maioria dos casos, use o tipo 1 (Folha mensal), que já contabiliza as "
            "rubricas de férias no modelo BHub."
        )

    adicionar = st.form_submit_button("➕ Adicionar departamento")
    if adicionar:
        # Departamento agora é opcional (2026-11-30, a pedido do Robert: teste
        # de empresa que não trabalha com departamento no Domínio) — em branco
        # é uma configuração válida, não bloqueia mais o cadastro.
        st.session_state.departamentos.append(TratativaDepartamento(
            id=st.session_state.proximo_id_departamento,
            departamento=departamento_novo.strip(),
            natureza_empresa=natureza_empresa_novo,
            tipo_integracao=tipo_integracao_novo,
            ultimo_historico=int(ultimo_historico_novo),
            ultimo_lancamento=int(ultimo_lancamento_novo),
            grupo_conta_especifico=grupo_conta_especifico_novo.strip(),
        ))
        st.session_state.proximo_id_departamento += 1

if st.session_state.departamentos:
    st.caption("Pode editar qualquer campo de um departamento já adicionado direto na tabela abaixo.")
    df_departamentos = pd.DataFrame([
        {
            "id": t.id,
            "departamento": t.departamento,
            "natureza": t.natureza_empresa,
            "tipo_integracao": t.tipo_integracao,
            "ultimo_historico": t.ultimo_historico,
            "ultimo_lancamento": t.ultimo_lancamento,
            "grupo_conta_especifico": t.grupo_conta_especifico,
            "remover": False,
        }
        for t in st.session_state.departamentos
    ])
    df_departamentos_editado = st.data_editor(
        df_departamentos,
        width="stretch",
        hide_index=True,
        disabled=["id"],
        column_config={
            "departamento": st.column_config.TextColumn("Departamento"),
            "natureza": st.column_config.SelectboxColumn(
                "Natureza",
                options=bhub_model.NATUREZAS_EMPRESA,
                format_func=lambda v: bhub_model.NATUREZAS_EMPRESA_LABELS[v],
            ),
            "tipo_integracao": st.column_config.SelectboxColumn(
                "Tipo da Integração",
                options=sorted(bhub_model.TIPO_INTEGRACAO_LABELS),
                format_func=lambda v: bhub_model.TIPO_INTEGRACAO_LABELS[v],
            ),
            "ultimo_historico": st.column_config.NumberColumn("Último histórico", min_value=0, step=1),
            "ultimo_lancamento": st.column_config.NumberColumn("Último lançamento", min_value=0, step=1),
            "grupo_conta_especifico": st.column_config.TextColumn(
                "Grupo específico (opcional)",
                help="Vazio = busca por natureza (padrão). Preenchido = restringe a esse grupo/subgrupo do plano da empresa.",
            ),
            "remover": st.column_config.CheckboxColumn("Remover"),
        },
        key="editor_departamentos",
    )

    # Aplica edições e remoções de volta na lista de departamentos. Comparar
    # com a lista atual antes de reatribuir evita um rerun em loop quando nada
    # mudou de fato.
    departamentos_editados = [
        TratativaDepartamento(
            id=int(linha["id"]),
            departamento=str(linha.get("departamento") or "").strip(),
            natureza_empresa=linha["natureza"],
            tipo_integracao=int(linha["tipo_integracao"]),
            ultimo_historico=int(linha["ultimo_historico"]),
            ultimo_lancamento=int(linha["ultimo_lancamento"]),
            grupo_conta_especifico=str(linha.get("grupo_conta_especifico") or "").strip(),
        )
        for _, linha in df_departamentos_editado.iterrows()
        if not linha["remover"]
    ]
    if departamentos_editados != st.session_state.departamentos:
        st.session_state.departamentos = departamentos_editados
        st.rerun()
else:
    st.info("Nenhum departamento adicionado ainda.")

# --- 2. Rubricas a processar --------------------------------------------------
st.markdown("### 2. Rubricas a processar")
st.caption(
    "Todas as rubricas vêm marcadas por padrão — desmarque as que você não "
    "quer contabilizar neste processo, ou baixe um PDF de registro com a "
    "seleção atual."
)

arquivo_relatorio_341 = st.file_uploader(
    'Relatório "Relação de Rubricas/Itens Não Configurados" do Domínio (PDF) — '
    "opcional se você já enviou a relação de rubricas da empresa na barra "
    "lateral (usa pra pré-selecionar por Tipo da Integração); ou envie só "
    "este relatório, sem a relação completa, se for tudo que você tiver",
    type=["pdf"], key="upload_relatorio_341",
)

def _chave_departamento(tipo, departamento):
    return (tipo, relatorio_341.normalizar_codigo_departamento(departamento) if departamento else "")


# Ao subir um relatório novo, cria sozinho uma linha na seção 1 pra cada
# (Tipo da Integração, departamento) do relatório que ainda não exista lá —
# só ficam pendentes Natureza (padrão Despesa Administrativa), Último
# histórico e Último lançamento. Só roda uma vez por arquivo: linhas
# removidas pelo usuário não voltam até subir outro relatório.
if arquivo_relatorio_341 is not None:
    identidade_relatorio = (arquivo_relatorio_341.file_id, arquivo_relatorio_341.name)
    if st.session_state.get("departamentos_relatorio_identidade") != identidade_relatorio:
        st.session_state.departamentos_relatorio_identidade = identidade_relatorio
        arquivo_relatorio_341.seek(0)
        por_tipo_e_departamento = relatorio_341.extrair_itens_por_tipo_e_departamento(arquivo_relatorio_341)
        arquivo_relatorio_341.seek(0)
        existentes = {
            _chave_departamento(t.tipo_integracao, t.departamento)
            for t in st.session_state.departamentos
        }
        criados = []
        for tipo in sorted(por_tipo_e_departamento):
            for departamento in por_tipo_e_departamento[tipo]:
                codigo = departamento or ""
                chave = _chave_departamento(tipo, codigo)
                if chave in existentes:
                    continue
                existentes.add(chave)
                st.session_state.departamentos.append(TratativaDepartamento(
                    id=st.session_state.proximo_id_departamento,
                    departamento=codigo,
                    natureza_empresa="despesa_administrativa",
                    tipo_integracao=tipo,
                    ultimo_historico=0,
                    ultimo_lancamento=0,
                    grupo_conta_especifico="",
                ))
                st.session_state.proximo_id_departamento += 1
                criados.append(
                    f"{bhub_model.TIPO_INTEGRACAO_LABELS.get(tipo, tipo)}"
                    + (f" / depto {codigo}" if codigo else " / sem departamento")
                )
        st.session_state.aviso_departamentos_criados = criados
        st.session_state.secoes_sem_importacao = relatorio_341.extrair_secoes_sem_importacao(arquivo_relatorio_341)
        arquivo_relatorio_341.seek(0)
        if criados:
            st.rerun()

if arquivo_relatorio_341 is not None and st.session_state.get("aviso_departamentos_criados"):
    criados = st.session_state.aviso_departamentos_criados
    st.success(
        f"{len(criados)} departamento(s) criado(s) na seção 1 a partir do "
        f"relatório: {'; '.join(criados)}. Confira a Natureza e preencha "
        "Último histórico e Último lançamento na tabela da seção 1, acima."
    )

if arquivo_relatorio_341 is not None:
    for secao, itens in (st.session_state.get("secoes_sem_importacao") or {}).items():
        lista = "; ".join(f"{codigo} - {nome}" for codigo, nome in itens.items())
        st.warning(
            f'Seção "{secao}" do relatório ({len(itens)} rubrica(s)): {lista}. '
            "Fica fora da folha mensal, não tem departamento e hoje não existe "
            "forma de importação no Domínio — não entra no processamento; "
            "trate manualmente."
        )

if arquivo_rubricas is None and arquivo_relatorio_341 is None:
    st.info(
        "Envie a relação de rubricas da empresa (barra lateral) ou o "
        "relatório acima para escolher quais rubricas processar."
    )
else:
    usando_so_relatorio = arquivo_rubricas is None
    if usando_so_relatorio:
        identidade_fonte = ("relatorio_341", arquivo_relatorio_341.file_id, arquivo_relatorio_341.name)
    else:
        identidade_fonte = ("relacao", arquivo_rubricas.file_id, arquivo_rubricas.name)

    if st.session_state.get("rubricas_arquivo_identidade") != identidade_fonte:
        if usando_so_relatorio:
            # Sem a relação de rubricas completa: usa o próprio relatório
            # como lista de rubricas (só código + nome — sem codi_emp/código
            # eSocial, que o relatório não traz; o matching cai pra
            # nome_exato/nome_aproximado nesse caso, que já é suportado).
            # Guarda a estrutura POR DEPARTAMENTO (não achatada) — um mesmo
            # relatório pode ter vários departamentos dentro do mesmo Tipo de
            # folha, com a MESMA rubrica repetida em departamentos diferentes
            # (2026-10-24, a pedido do Robert); a seção 3 cruza cada
            # departamento configurado na tela com o departamento certo do
            # relatório na hora de montar as rubricas de cada tratativa.
            itens_por_tipo_e_departamento = relatorio_341.extrair_itens_por_tipo_e_departamento(arquivo_relatorio_341)
            itens_unicos = {}
            for por_departamento in itens_por_tipo_e_departamento.values():
                for itens in por_departamento.values():
                    itens_unicos.update(itens)
            st.session_state.rubricas_todas = [
                empresa_loader.RubricaEmpresa(codigo=codigo, nome=nome, codigo_esocial="", codi_emp="")
                for codigo, nome in itens_unicos.items()
            ]
            st.session_state.rubricas_por_tipo_relatorio = itens_por_tipo_e_departamento
        else:
            st.session_state.rubricas_todas = empresa_loader.carregar_rubricas_empresa(arquivo_rubricas)
            st.session_state.rubricas_por_tipo_relatorio = None
        st.session_state.rubricas_selecionadas = {r.codigo for r in st.session_state.rubricas_todas}
        st.session_state.rubricas_arquivo_identidade = identidade_fonte

    rubricas_todas = st.session_state.rubricas_todas

    if usando_so_relatorio:
        resumo_por_tipo = ", ".join(
            f"{bhub_model.TIPO_INTEGRACAO_LABELS.get(tipo, tipo)}: "
            f"{sum(len(c) for c in por_departamento.values())} rubrica(s) em "
            f"{len(por_departamento)} departamento(s) do relatório"
            for tipo, por_departamento in sorted(st.session_state.rubricas_por_tipo_relatorio.items())
        )
        st.info(
            f"Sem a relação de rubricas completa da empresa — usando o "
            f"relatório como lista: {len(rubricas_todas)} rubrica(s), já "
            f"separadas por Tipo da Integração e por Departamento ({resumo_por_tipo}). "
            "Cada departamento (seção 1) vai processar só as rubricas do seu "
            "próprio Tipo E do SEU código de departamento no relatório — sem "
            "bater nenhum departamento, usa todas as rubricas do tipo (de "
            "qualquer departamento do relatório), com aviso na hora de processar."
        )
    else:
        st.caption(f"{len(st.session_state.rubricas_selecionadas)} de {len(rubricas_todas)} rubricas selecionadas.")

        st.markdown("#### Selecionar automaticamente a partir do relatório (opcional)")
        st.caption(
            "Use o relatório enviado acima pra já vir selecionado, separado "
            "por Tipo da Integração — cada departamento (seção 1) vai "
            "processar só as rubricas do SEU tipo (ex.: um departamento de "
            "Provisão só processa as rubricas que o relatório marcou como "
            "Provisão)."
        )
        if arquivo_relatorio_341 is not None and st.button("Aplicar seleção do relatório"):
            itens_por_tipo_e_departamento = relatorio_341.extrair_itens_por_tipo_e_departamento(arquivo_relatorio_341)
            codigos_disponiveis = {r.codigo for r in rubricas_todas}

            # Guarda a estrutura POR DEPARTAMENTO (a seção 3 cruza cada
            # tratativa com o departamento certo do relatório), já filtrada
            # pelos códigos que existem na relação de rubricas enviada.
            itens_validos = {
                tipo: {
                    departamento: {cod: nome for cod, nome in itens.items() if cod in codigos_disponiveis}
                    for departamento, itens in por_departamento.items()
                }
                for tipo, por_departamento in itens_por_tipo_e_departamento.items()
            }

            todos_codigos_relatorio = {
                cod
                for por_departamento in itens_por_tipo_e_departamento.values()
                for itens in por_departamento.values()
                for cod in itens
            }
            codigos_nao_encontrados = todos_codigos_relatorio - codigos_disponiveis

            st.session_state.rubricas_por_tipo_relatorio = itens_validos
            st.session_state.rubricas_selecionadas = {
                cod
                for por_departamento in itens_validos.values()
                for itens in por_departamento.values()
                for cod in itens
            }

            resumo_por_tipo = ", ".join(
                f"{bhub_model.TIPO_INTEGRACAO_LABELS.get(tipo, tipo)}: "
                f"{sum(len(c) for c in por_departamento.values())} rubrica(s) em "
                f"{len(por_departamento)} departamento(s)"
                for tipo, por_departamento in sorted(itens_validos.items())
            )
            st.success(
                f"{len(st.session_state.rubricas_selecionadas)} rubrica(s) selecionadas a partir "
                f"do relatório, por Tipo da Integração e Departamento — {resumo_por_tipo}."
            )
            if codigos_nao_encontrados:
                amostra = ", ".join(sorted(codigos_nao_encontrados, key=lambda c: (len(c), c))[:20])
                st.warning(
                    f"{len(codigos_nao_encontrados)} código(s) do relatório não bateram "
                    f"com nenhuma rubrica da relação enviada (conferir se é o arquivo "
                    f"certo da mesma empresa): {amostra}"
                    + ("..." if len(codigos_nao_encontrados) > 20 else "")
                )
            st.rerun()

    if st.session_state.get("rubricas_por_tipo_relatorio"):
        st.caption(
            "⚠️ Seleção por relatório ativa: cada departamento vai usar só as "
            "rubricas do seu próprio Tipo da Integração ao processar. "
            '"Selecionar todas"/"Desmarcar todas" abaixo desativa esse '
            "modo e volta a aplicar a mesma seleção pra todos os departamentos."
        )

    col_busca, col_sel_todas, col_sel_nenhuma = st.columns([3, 1, 1])
    busca_rubrica = col_busca.text_input(
        "Buscar por código ou nome (só filtra a lista abaixo, não muda o que já está selecionado)",
        key="busca_rubricas",
    )
    if col_sel_todas.button("Selecionar todas"):
        st.session_state.rubricas_selecionadas = {r.codigo for r in rubricas_todas}
        st.session_state.rubricas_por_tipo_relatorio = None
        st.rerun()
    if col_sel_nenhuma.button("Desmarcar todas"):
        st.session_state.rubricas_selecionadas = set()
        st.session_state.rubricas_por_tipo_relatorio = None
        st.rerun()

    rubricas_exibidas = rubricas_todas
    if busca_rubrica:
        termo = busca_rubrica.strip().lower()
        rubricas_exibidas = [
            r for r in rubricas_exibidas
            if termo in r.codigo.lower() or termo in r.nome.lower()
        ]

    df_selecao_rubricas = pd.DataFrame([
        {
            "incluir": r.codigo in st.session_state.rubricas_selecionadas,
            "codigo": r.codigo,
            "nome": r.nome,
        }
        for r in rubricas_exibidas
    ])
    df_selecao_editada = st.data_editor(
        df_selecao_rubricas,
        width="stretch",
        hide_index=True,
        disabled=["codigo", "nome"],
        column_config={
            "incluir": st.column_config.CheckboxColumn("Incluir"),
            "codigo": st.column_config.TextColumn("Código"),
            "nome": st.column_config.TextColumn("Nome da rubrica"),
        },
        key="editor_selecao_rubricas",
    )
    for _, linha in df_selecao_editada.iterrows():
        if linha["incluir"]:
            st.session_state.rubricas_selecionadas.add(linha["codigo"])
        else:
            st.session_state.rubricas_selecionadas.discard(linha["codigo"])

    st.markdown("#### Relatório opcional da seleção (PDF)")
    st.caption(
        "Documento auxiliar só pra registro/conferência de quais rubricas foram "
        "escolhidas — não é o arquivo que vai pro Domínio."
    )
    if st.button("Gerar PDF com as rubricas selecionadas"):
        pdf_selecao = exportar_revisao.gerar_pdf_selecao_rubricas(
            rubricas_todas, st.session_state.rubricas_selecionadas
        )
        st.download_button(
            "Baixar PDF da seleção",
            data=pdf_selecao,
            file_name="rubricas_selecionadas.pdf",
            mime="application/pdf",
        )

# --- 3. Gerar tabela de revisão ----------------------------------------------
st.markdown("### 3. Gerar tabela de revisão")
pode_processar = (
    arquivo_plano_contas is not None
    and (arquivo_rubricas is not None or arquivo_relatorio_341 is not None)
    and bool(st.session_state.get("rubricas_selecionadas"))
    and len(st.session_state.departamentos) > 0
)
if not pode_processar:
    st.info(
        "Envie o plano de contas e a relação de rubricas (ou o relatório de "
        "não configurados, seção 2), selecione ao menos uma rubrica e "
        "adicione ao menos um departamento para liberar o processamento."
    )

if st.button("Processar rubricas da empresa", disabled=not pode_processar):
    try:
        contas_empresa = empresa_loader.carregar_plano_contas_empresa(arquivo_plano_contas)
    except Exception as exc:
        st.error(f'Não consegui ler o plano de contas "{arquivo_plano_contas.name}": {exc}')
        try:
            amostra = empresa_loader._ler_planilha(arquivo_plano_contas, header=None).dropna(how="all").head(12)
            st.caption("Primeiras linhas do arquivo, como o app leu:")
            st.dataframe(amostra.dropna(axis=1, how="all").fillna("").astype(str))
        except Exception as exc_amostra:
            st.caption(f"Nem a leitura bruta funcionou: {type(exc_amostra).__name__}: {exc_amostra}")
        st.stop()

    rubricas_por_tipo_relatorio = st.session_state.get("rubricas_por_tipo_relatorio")
    if rubricas_por_tipo_relatorio:
        # Seleção por relatório 341 ativa: cada departamento só recebe as
        # rubricas do SEU Tipo da Integração E do SEU código de departamento
        # no relatório (2026-10-24) — cruzadas com o que ainda está marcado
        # na tabela (desmarcar uma rubrica manualmente continua valendo). Sem
        # bater o departamento, cai pra todas as rubricas do tipo (qualquer
        # departamento do relatório) e avisa — não trava o processamento.
        rubricas_empresa = {}
        departamentos_sem_match_exato = []
        for tratativa in st.session_state.departamentos:
            itens, bateu_exato = relatorio_341.selecionar_itens_para_departamento(
                rubricas_por_tipo_relatorio, tratativa.tipo_integracao, tratativa.departamento
            )
            if itens and not bateu_exato and tratativa.departamento:
                # Departamento em branco de propósito (empresa sem
                # departamento no Domínio) não é "não bateu" — é esperado.
                departamentos_sem_match_exato.append(tratativa.departamento)
            if arquivo_rubricas is None:
                # Só o relatório: o nome tem que vir da seção do PRÓPRIO tipo —
                # Empresa/Provisão reaproveitam códigos da Folha com outro
                # significado (Rhenus: 13 = salário adiantado na Folha,
                # encargos INSS terceiros nas Provisões).
                rubricas_empresa[tratativa.id] = [
                    empresa_loader.RubricaEmpresa(codigo=codigo, nome=nome, codigo_esocial="", codi_emp="")
                    for codigo, nome in itens.items()
                    if codigo in st.session_state.rubricas_selecionadas
                ]
            else:
                codigos_da_tratativa = set(itens) & st.session_state.rubricas_selecionadas
                rubricas_empresa[tratativa.id] = [
                    r for r in st.session_state.rubricas_todas if r.codigo in codigos_da_tratativa
                ]
        if departamentos_sem_match_exato:
            st.warning(
                "Departamento(s) "
                + ", ".join(f'"{d}"' for d in departamentos_sem_match_exato)
                + " não bateram com nenhum código de departamento do relatório pro "
                "Tipo da Integração configurado — usando todas as rubricas desse "
                "tipo, de qualquer departamento do relatório, pra esse(s) "
                "departamento(s). Confira se o código do departamento na seção 1 "
                "está igual ao do relatório (ex.: \"1003\")."
            )
    else:
        rubricas_empresa = [
            r for r in st.session_state.rubricas_todas
            if r.codigo in st.session_state.rubricas_selecionadas
        ]

    total_departamentos = len(st.session_state.departamentos)
    barra = st.progress(0.0)
    status = st.empty()
    inicio = time.monotonic()

    def _atualizar_progresso(indice_departamento, total_deptos, i, total):
        decorrido = time.monotonic() - inicio
        feito = (indice_departamento - 1) / total_deptos + (i / total) / total_deptos if total else 0
        restante = (decorrido / feito - decorrido) if feito else 0
        barra.progress(min(feito, 1.0))
        status.text(
            f"Departamento {indice_departamento}/{total_deptos} — {i}/{total} rubricas "
            f"— tempo restante estimado: {formatar_tempo(restante)}"
        )

    st.session_state.tabela_revisao = build_review.montar_tabela_revisao_multi(
        modelo, contas_empresa, rubricas_empresa, st.session_state.departamentos,
        progress_callback=_atualizar_progresso,
    )
    barra.empty()
    status.empty()

df = st.session_state.tabela_revisao

if df is not None and not df.empty:
    st.markdown("### 4. Revisão")

    st.markdown("#### Por departamento")
    resumo = (
        df.groupby(["departamento", "situacao"]).size().unstack(fill_value=0)
    )
    st.dataframe(resumo, width="stretch")

    departamentos_disponiveis = sorted(df["departamento"].unique())
    departamentos_selecionados = st.multiselect(
        "Departamento(s) para revisar (deixe todos marcados para revisar de uma vez só)",
        options=departamentos_disponiveis,
        default=departamentos_disponiveis,
    )

    df_filtrado = df[df["departamento"].isin(departamentos_selecionados)]
    contagem = df_filtrado["situacao"].value_counts()
    col1, col2, col3 = st.columns(3)
    col1.metric("Aprovadas", int((df_filtrado["situacao"] == "ok").sum()))
    col2.metric("Informativas sem contabilização", int(contagem.get("informativa_sem_contabilizacao", 0)))
    col3.metric("Precisam de revisão", int(len(df_filtrado) - (df_filtrado["situacao"] == "ok").sum() - contagem.get("informativa_sem_contabilizacao", 0)))

    df_visivel = df_filtrado[df_filtrado["situacao"] != "informativa_sem_contabilizacao"].copy()
    df_editado = st.data_editor(
        df_visivel,
        width="stretch",
        num_rows="fixed",
        column_config={"aprovado": st.column_config.CheckboxColumn("Aprovado")},
        key="editor_revisao",
    )
    # Grava as edições de volta na tabela mestra (por índice, todas as colunas
    # editadas — não só "aprovado") — assim, trocar o filtro de departamento não
    # perde a revisão já feita nos outros.
    st.session_state.tabela_revisao.loc[df_editado.index, df_editado.columns] = df_editado
    df = st.session_state.tabela_revisao

    # A tabela completa pra exportação sempre cobre TODOS os departamentos já
    # revisados (o filtro acima é só pra facilitar a tela, não restringe o que
    # vai pro arquivo final).
    df_completo = df

    st.markdown("#### Baixar tabela de revisão")
    formato = st.selectbox("Formato", options=list(exportar_revisao.FORMATOS))
    info_formato = exportar_revisao.FORMATOS[formato]
    conteudo = info_formato["gerador"](df_completo)
    st.download_button(
        f"Baixar revisão ({formato})",
        data=conteudo,
        file_name=f"revisao_rubricas.{info_formato['extensao']}",
        mime=info_formato["mime"],
    )

    st.markdown("#### Reenviar tabela de revisão corrigida")
    st.caption(
        "Baixou a tabela acima, corrigiu no Excel (contas, aprovação, o que for) "
        "e quer aplicar de volta em vez de editar linha a linha na tela? Envie o "
        "arquivo aqui (CSV ou XLSX — não o PDF, que só tem um recorte de colunas)."
    )
    arquivo_revisao_corrigida = st.file_uploader(
        "Tabela de revisão corrigida", type=["csv", "xlsx"], key="upload_revisao_corrigida"
    )
    if arquivo_revisao_corrigida is not None:
        if st.button("Aplicar correções do arquivo enviado"):
            if arquivo_revisao_corrigida.name.lower().endswith(".csv"):
                df_corrigido = pd.read_csv(arquivo_revisao_corrigida)
            else:
                df_corrigido = pd.read_excel(arquivo_revisao_corrigida)

            colunas_chave = ["tratativa_id", "numero_rubrica_empresa"]
            faltando = [c for c in colunas_chave if c not in df_corrigido.columns]
            if faltando:
                st.error(
                    f"O arquivo enviado não tem as colunas {', '.join(faltando)}, "
                    "necessárias pra saber qual linha é qual — baixe a tabela desta "
                    "tela, edite por cima dela, e envie de volta sem remover colunas."
                )
            else:
                # dtype "object" nas duas pontas: o pandas 3.0 usa por padrão
                # um dtype de texto estrito (Arrow) que rejeita gravar um
                # inteiro ou um NaN puro numa coluna que ele decidiu que é
                # "str" — bateu nisso tanto com `.loc[...] = ...` quanto com
                # `DataFrame.update()`. "object" aceita qualquer valor Python
                # livremente, igual o pandas se comportava antes da v3.
                mestre = st.session_state.tabela_revisao.copy().astype(object)
                df_corrigido = df_corrigido.astype(object)

                chave_mestre = mestre["tratativa_id"].astype(str) + "|" + mestre["numero_rubrica_empresa"].astype(str)
                chave_corrigido = df_corrigido["tratativa_id"].astype(str) + "|" + df_corrigido["numero_rubrica_empresa"].astype(str)

                mestre.index = chave_mestre
                df_corrigido.index = chave_corrigido
                # As colunas-chave identificam a linha — não "corrigir" (e o
                # CSV muda o tipo delas: vira int, perde zero à esquerda etc.
                # se o pandas inferir número — só usar pra achar a linha certa).
                colunas_para_atualizar = [
                    c for c in df_corrigido.columns if c in mestre.columns and c not in colunas_chave
                ]

                chaves_validas = df_corrigido.index[df_corrigido.index.isin(mestre.index)]
                chaves_invalidas = len(df_corrigido) - len(chaves_validas)

                # Atualização célula a célula, pulando NaN — célula vazia na
                # planilha não apaga o valor original.
                for chave in chaves_validas:
                    linha_corrigida = df_corrigido.loc[chave]
                    for coluna in colunas_para_atualizar:
                        valor = linha_corrigida[coluna]
                        if pd.notna(valor):
                            mestre.at[chave, coluna] = valor

                mestre["aprovado"] = mestre["aprovado"].astype(bool)
                st.session_state.tabela_revisao = mestre.reset_index(drop=True)

                st.success(f"{len(chaves_validas)} linha(s) atualizadas a partir do arquivo enviado.")
                if chaves_invalidas:
                    st.warning(
                        f"{chaves_invalidas} linha(s) do arquivo enviado não bateram com "
                        "nenhuma linha da tabela atual (a tabela pode ter sido reprocessada "
                        "depois que você baixou esse arquivo) — foram ignoradas."
                    )
                st.rerun()

    st.markdown("### 5. Gerar arquivos para o Domínio")
    campos_obrigatorios_ok = bool(codigo_empresa) and bool(cnpj_empresa)
    if not campos_obrigatorios_ok:
        st.info("Preencha código da empresa e CNPJ na barra lateral para liberar a geração dos arquivos.")

    if len(st.session_state.departamentos) > 1:
        st.caption(
            "ℹ️ Número de lançamento: sequência própria por departamento. Número "
            "de histórico: **compartilhado entre departamentos** — a mesma "
            "rubrica usada em mais de um departamento reaproveita o mesmo número "
            "de histórico; a sequência para números novos começa no \"último "
            "histórico\" do **primeiro departamento cadastrado** "
            f"(\"{st.session_state.departamentos[0].departamento}\") — o valor "
            "configurado nos demais departamentos não é usado."
        )
        historicos_divergentes = {
            t.ultimo_historico for t in st.session_state.departamentos
        }
        if len(historicos_divergentes) > 1:
            st.warning(
                "Os departamentos têm valores diferentes de \"último histórico\" "
                "configurados — como a numeração agora é compartilhada, só o do "
                f"primeiro departamento (\"{st.session_state.departamentos[0].departamento}\", "
                f"{st.session_state.departamentos[0].ultimo_historico}) será usado; "
                "confira se é esse mesmo o número certo antes de gerar."
            )

    departamentos_para_exportar = sorted(df_completo["departamento"].unique())
    tipos_para_exportar = sorted(df_completo["tipo_integracao"].unique())

    col_filtro_dep, col_filtro_tipo = st.columns(2)
    with col_filtro_dep:
        departamentos_selecionados_export = st.multiselect(
            "Departamento(s) a exportar",
            options=departamentos_para_exportar,
            default=departamentos_para_exportar,
            key="export_departamentos",
        )
    with col_filtro_tipo:
        tipos_selecionados_export = st.multiselect(
            "Tipo(s) de Integração a exportar",
            options=tipos_para_exportar,
            default=tipos_para_exportar,
            format_func=lambda v: bhub_model.TIPO_INTEGRACAO_LABELS.get(v, str(v)),
            key="export_tipos_integracao",
        )

    modo_exportacao = st.radio(
        "Como emitir",
        options=["combinado", "separado"],
        format_func=lambda v: (
            "Um arquivo combinado (todos os departamentos/tipos selecionados juntos)"
            if v == "combinado"
            else "Um arquivo por departamento (separados, dentro de um .zip)"
        ),
        horizontal=True,
    )

    if st.button("Gerar EVENTO / INTEGRA / Históricos", disabled=not campos_obrigatorios_ok):
        linhas_resolvidas = build_review.linhas_aprovadas_para_exportacao(df_completo)
        linhas_filtradas = [
            linha for linha in linhas_resolvidas
            if linha.departamento in departamentos_selecionados_export
            and linha.tipo_integracao in tipos_selecionados_export
        ]
        if not linhas_filtradas:
            st.session_state.arquivos_gerados = None
            st.warning("Nenhuma linha aprovada dentro do filtro escolhido — nada para gerar.")
        else:
            numeracao_por_tratativa = {
                t.id: {"ultimo_historico": t.ultimo_historico, "ultimo_lancamento": t.ultimo_lancamento}
                for t in st.session_state.departamentos
            }
            # Contador de histórico GLOBAL (2026-09-18): criado uma vez só, fora
            # do laço, e passado adiante em cada chamada de gerar_arquivos_dominio
            # — mesma rubrica em departamentos diferentes reaproveita o mesmo
            # número de histórico; se o texto for inédito, a sequência CONTINUA
            # de onde o departamento anterior parou (não reinicia por
            # departamento). Ver dominio_export.novo_estado_historico.
            estado_historico = dominio_export.novo_estado_historico(numeracao_por_tratativa)

            if modo_exportacao == "combinado":
                evento_txt, integra_txt, linhas_numeradas, estado_historico = gerar_arquivos_dominio(
                    linhas_filtradas, codigo_empresa, numeracao_por_tratativa, estado_historico,
                )
                historicos_txt, avisos = historico_export.gerar_arquivo_historicos(linhas_numeradas, cnpj_empresa)
                departamentos_gerados = sorted({linha.departamento for linha in linhas_filtradas})
                st.session_state.arquivos_gerados = {
                    "modo": "combinado",
                    "evento_txt": evento_txt,
                    "integra_txt": integra_txt,
                    "historicos_txt": historicos_txt,
                    "avisos": len(avisos),
                    "total_linhas": len(linhas_filtradas),
                    "departamentos": departamentos_gerados,
                }
            else:
                buffer_zip = io.BytesIO()
                avisos_totais = 0
                with zipfile.ZipFile(buffer_zip, "w", zipfile.ZIP_DEFLATED) as arquivo_zip:
                    for departamento in departamentos_selecionados_export:
                        linhas_departamento = [l for l in linhas_filtradas if l.departamento == departamento]
                        if not linhas_departamento:
                            continue
                        evento_txt, integra_txt, linhas_numeradas, estado_historico = gerar_arquivos_dominio(
                            linhas_departamento, codigo_empresa, numeracao_por_tratativa, estado_historico,
                        )
                        historicos_txt, avisos = historico_export.gerar_arquivo_historicos(linhas_numeradas, cnpj_empresa)
                        avisos_totais += len(avisos)
                        sufixo = "".join(c if c.isalnum() else "_" for c in departamento)
                        arquivo_zip.writestr(f"EVENTO_{sufixo}.txt", evento_txt)
                        arquivo_zip.writestr(f"INTEGRA_{sufixo}.txt", integra_txt)
                        arquivo_zip.writestr(f"Historicos_{sufixo}.txt", historicos_txt)

                st.session_state.arquivos_gerados = {
                    "modo": "separado",
                    "zip_bytes": buffer_zip.getvalue(),
                    "avisos": avisos_totais,
                    "total_linhas": len(linhas_filtradas),
                    "total_departamentos": len(departamentos_selecionados_export),
                }

    # Guardado no session_state (em vez de baixo do `if st.button(...)` acima) —
    # clicar em qualquer download_button dispara um rerun do Streamlit, e nesse
    # rerun o st.button("Gerar...") volta a False, fazendo o bloco inteiro (e os
    # OUTROS botões de download ainda não clicados) sumir da tela antes que dê
    # tempo de baixar todos. Renderizando a partir do session_state aqui fora,
    # os botões sobrevivem a qualquer rerun (2026-09-17).
    arquivos_gerados = st.session_state.get("arquivos_gerados")
    if arquivos_gerados:
        if arquivos_gerados["modo"] == "combinado":
            if arquivos_gerados["avisos"]:
                st.warning(
                    f"{arquivos_gerados['avisos']} histórico(s) usaram um template ainda não "
                    "confirmado com o Robert para este tipo/natureza de rubrica — revise antes "
                    "de importar no Domínio."
                )
            st.success(
                f"{arquivos_gerados['total_linhas']} rubricas geradas, cobrindo "
                f"{len(arquivos_gerados['departamentos'])} departamento(s): "
                f"{', '.join(arquivos_gerados['departamentos'])}."
            )
            c1, c2, c3 = st.columns(3)
            c1.download_button(
                "Baixar EVENTO.txt", data=arquivos_gerados["evento_txt"],
                file_name="EVENTO.txt", mime="text/plain", key="download_evento",
            )
            c2.download_button(
                "Baixar INTEGRA.txt", data=arquivos_gerados["integra_txt"],
                file_name="INTEGRA.txt", mime="text/plain", key="download_integra",
            )
            c3.download_button(
                "Baixar Históricos.txt", data=arquivos_gerados["historicos_txt"],
                file_name="Historicos.txt", mime="text/plain", key="download_historicos",
            )
        else:
            if arquivos_gerados["avisos"]:
                st.warning(
                    f"{arquivos_gerados['avisos']} histórico(s), no total, usaram um template "
                    "ainda não confirmado com o Robert para aquele tipo/natureza de rubrica — "
                    "revise antes de importar no Domínio."
                )
            st.success(
                f"{arquivos_gerados['total_linhas']} rubricas geradas, em "
                f"{arquivos_gerados['total_departamentos']} arquivo(s) separado(s) por departamento."
            )
            st.download_button(
                "Baixar arquivos separados por departamento (.zip)",
                data=arquivos_gerados["zip_bytes"],
                file_name="rubricas_por_departamento.zip",
                mime="application/zip",
                key="download_zip_departamentos",
            )
