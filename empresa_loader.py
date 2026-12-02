"""Lê o plano de contas e a relação de rubricas exportados do Domínio por uma
empresa fora do padrão BHub (.xls BIFF2 antigo ou .xlsx).

Reconstruído em 2026-08-19 a partir de notas.md — os nomes de coluna abaixo
(codi_cta/clas_cta/tipo_cta/nome_cta para o plano de contas; i_eventos/codi_emp/
nome/codigo_esocial para a relação de rubricas) foram confirmados no piloto
original com a empresa Nova Rede.
"""

import io
import struct
from dataclasses import dataclass, field

import olefile
import pandas as pd
import xlrd

from bhub_model import derivar_natureza_por_nome


@dataclass
class ContaEmpresa:
    codigo: str
    nome: str
    clas_cta: str
    tipo_cta: str  # "A" analítica / "S" sintética
    natureza: str = "desconhecida"
    # Nome de CADA grupo/subgrupo ancestral na hierarquia do plano da empresa
    # (não só o de nível 1, que já vira `natureza`) — usado pelo filtro
    # opcional "grupo específico" por departamento (2026-09-30, a pedido do
    # Robert: empresas cujo plano de contas precisa ser restrito a um grupo
    # mais específico que só ativo/passivo/receita/despesa).
    grupos_ancestrais: list = field(default_factory=list)


@dataclass
class RubricaEmpresa:
    codigo: str  # i_eventos — código da rubrica no catálogo da própria empresa
    nome: str
    codigo_esocial: str
    codi_emp: str


def _ler_planilha(caminho, **kwargs):
    """`caminho` pode ser um caminho de arquivo (str/Path, uso via CLI) ou um
    arquivo enviado pelo Streamlit (`UploadedFile`, uso via streamlit_app.py).
    Bug real corrigido em 2026-08-21: `str(caminho)` transformava o objeto de
    upload na sua representação tipo "UploadedFile(file_id=...)" e essa string
    virava o "caminho" passado pro pandas — dava FileNotFoundError, porque não
    existe arquivo nenhum com esse nome no disco. Usar `.name` só pra decidir o
    engine, e passar o objeto original (arquivo-like) pro pandas."""
    nome = getattr(caminho, "name", caminho)
    if hasattr(caminho, "seek"):
        caminho.seek(0)
    if not str(nome).lower().endswith(".xls"):
        return pd.read_excel(caminho, engine="openpyxl", **kwargs)
    try:
        return pd.read_excel(caminho, engine="xlrd", **kwargs)
    except xlrd.XLRDError:
        if hasattr(caminho, "seek"):
            caminho.seek(0)
        return pd.read_excel(_abrir_xls_reparando(caminho), engine="xlrd", **kwargs)


def _abrir_xls_reparando(caminho):
    """Alguns .xls do Domínio (ex. relatório "Relação de Contas" da Rhenus,
    2026-12-02) gravam milhares de registros soltos entre o fim do bloco
    global e o início da planilha, e o endereço da planilha aponta pra esse
    lixo — o Excel abre, o xlrd recusa ("Expected BOF record"). Aponta cada
    planilha pro início real dela (registro BOF) e abre a partir daí."""
    dados = caminho.read() if hasattr(caminho, "read") else open(caminho, "rb").read()
    fluxo = bytearray(olefile.OleFileIO(io.BytesIO(dados)).openstream("Workbook").read())

    inicios_planilha, enderecos_planilha = [], []
    pos = 0
    while pos + 4 <= len(fluxo):
        tipo, tamanho = struct.unpack("<HH", fluxo[pos:pos + 4])
        if tipo == 0x0809 and pos > 0:
            inicios_planilha.append(pos)
        elif tipo == 0x0085:
            enderecos_planilha.append(pos + 4)
        pos += 4 + tamanho
    for endereco, inicio in zip(enderecos_planilha, inicios_planilha):
        fluxo[endereco:endereco + 4] = struct.pack("<I", inicio)

    return xlrd.open_workbook(file_contents=bytes(fluxo), logfile=io.StringIO())


def _normalizar_colunas(df):
    return df.rename(columns={c: str(c).strip().lower() for c in df.columns})


def _str_numero(valor):
    if pd.isna(valor):
        return ""
    texto = str(valor).strip()
    if texto.endswith(".0"):
        texto = texto[:-2]
    return texto


_CABECALHO_RELATORIO_CONTAS = {
    "código": "codi_cta",
    "classificação": "clas_cta",
    "tipo": "tipo_cta",
    "descrição": "nome_cta",
}


def _plano_do_relatorio_impresso(df_bruto):
    """Lê o relatório impresso "Relação de Contas" do Domínio (cabeçalho
    Código/Classificação/Tipo/Descrição numa linha qualquer, repetido a cada
    página) no lugar da exportação em tabela (codi_cta/clas_cta/...). Devolve
    None se não achar esse cabeçalho."""
    colunas = None
    for _, linha in df_bruto.iterrows():
        rotulos = {str(v).strip().lower(): col for col, v in linha.items() if isinstance(v, str)}
        if set(_CABECALHO_RELATORIO_CONTAS) <= rotulos.keys():
            colunas = {destino: rotulos[rotulo] for rotulo, destino in _CABECALHO_RELATORIO_CONTAS.items()}
            break
    if colunas is None:
        return None
    codigos = pd.to_numeric(df_bruto[colunas["codi_cta"]], errors="coerce")
    linhas_conta = df_bruto[codigos.notna()]
    return pd.DataFrame({destino: linhas_conta[col].values for destino, col in colunas.items()})


def carregar_plano_contas_empresa(caminho):
    df = _normalizar_colunas(_ler_planilha(caminho))
    if "codi_cta" not in df.columns:
        df = _plano_do_relatorio_impresso(_ler_planilha(caminho, header=None))
        if df is None:
            raise ValueError(
                "Não reconheci o plano de contas: o arquivo precisa ter as colunas "
                "codi_cta, clas_cta, tipo_cta e nome_cta (exportação em tabela do "
                "Domínio) ou ser o relatório \"Relação de Contas\" (Código, "
                "Classificação, Tipo, Descrição)."
            )
    contas = []
    for _, linha in df.iterrows():
        codigo = _str_numero(linha.get("codi_cta"))
        if not codigo:
            continue
        contas.append(ContaEmpresa(
            codigo=codigo,
            nome=str(linha.get("nome_cta") or "").strip(),
            clas_cta=str(linha.get("clas_cta") or "").strip(),
            tipo_cta=str(linha.get("tipo_cta") or "").strip().upper(),
        ))
    _classificar_natureza_por_grupo_topo(contas)
    return contas


def _classificar_natureza_por_grupo_topo(contas):
    """Natureza da conta (ativo/passivo/receita/despesa) vem do nome do grupo de
    NÍVEL 1 do plano da própria empresa — o dígito inicial da classificação
    hierárquica não é comparável entre empresas (achado de notas.md 2026-07-14c)."""
    sinteticas = [c for c in contas if c.tipo_cta == "S" and c.clas_cta]
    for conta in contas:
        ancestrais = [
            s for s in sinteticas
            if s is not conta and conta.clas_cta.startswith(s.clas_cta)
        ]
        grupo_topo = min(ancestrais, key=lambda s: len(s.clas_cta), default=None)
        nome_referencia = grupo_topo.nome if grupo_topo else conta.nome
        conta.natureza = derivar_natureza_por_nome(nome_referencia)
        conta.grupos_ancestrais = [s.nome for s in ancestrais]


def carregar_rubricas_empresa(caminho):
    df = _normalizar_colunas(_ler_planilha(caminho))
    rubricas = []
    for _, linha in df.iterrows():
        codigo = _str_numero(linha.get("i_eventos"))
        if not codigo:
            continue
        rubricas.append(RubricaEmpresa(
            codigo=codigo,
            nome=str(linha.get("nome") or "").strip(),
            codigo_esocial=_str_numero(linha.get("codigo_esocial")),
            codi_emp=_str_numero(linha.get("codi_emp")),
        ))
    return rubricas
