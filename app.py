import streamlit as st
import json
import logging
import os
import re
from datetime import date
import pandas as pd
import requests
from pathlib import Path
from groq import Groq

# --- Configurações Iniciais ---
st.set_page_config(page_title="Agente Fiscal SICONFI", page_icon="🤖", layout="wide")

logging.basicConfig(
    filename="agent.log",
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

try:
    API_KEY = st.secrets["GROQ_SICONFI_API_KEY"]
except Exception:
    API_KEY = os.environ.get("GROQ_SICONFI_API_KEY", "")

# --- Memória ---
MEMORY_FILE = Path("memory.json")
def carregar_memoria():
    if MEMORY_FILE.exists():
        try: return json.loads(MEMORY_FILE.read_text())
        except: return {}
    return {}

def salvar_memoria(memoria):
    MEMORY_FILE.write_text(json.dumps(memoria, indent=2))

# --- Funções de Apoio (API do IBGE) ---
@st.cache_data(ttl=3600)
def get_estados():
    try:
        res = requests.get("https://servicodados.ibge.gov.br/api/v1/localidades/estados", timeout=10)
        res.raise_for_status()
        estados = sorted(res.json(), key=lambda x: x['sigla'])
        return {e['sigla']: e['id'] for e in estados}
    except Exception as e:
        st.error(f"Erro ao buscar estados: {e}")
        return {}

@st.cache_data(ttl=3600)
def get_municipios(uf_id):
    try:
        res = requests.get(f"https://servicodados.ibge.gov.br/api/v1/localidades/estados/{uf_id}/municipios", timeout=10)
        res.raise_for_status()
        municipios = sorted(res.json(), key=lambda x: x['nome'])
        return {m['nome']: m['id'] for m in municipios}
    except Exception as e:
        st.error(f"Erro ao buscar municípios: {e}")
        return {}

# --- Validação de ano fiscal fechado ---
def ultimo_ano_fechado():
    hoje = date.today()
    if (hoje.month, hoje.day) >= (4, 30):
        return hoje.year - 1
    return hoje.year - 2

# --- Extração SICONFI ---
def obter_dados_siconfi(ano: int, cod_ibge: int):
    if ano > ultimo_ano_fechado():
        logging.warning(f"Ano {ano} não é fiscalmente fechado. Último: {ultimo_ano_fechado()}.")
        return None
    try:
        from siconfipy import get_fiscal
        return get_fiscal(year=[ano], period=[3], cod=cod_ibge)
    except Exception as e:
        logging.error(f"Erro ao extrair dados do SICONFI: {e}")
        return None

# --- Extração robusta de DC e RCL ---
def extrair_dc_rcl(rgf):
    """Retorna (DC_bruta, RCL) ou (None, None) se não encontrados."""
    if rgf is None:
        return None, None

    dc = rgf[
        (rgf['anexo'].astype(str).str.contains('Anexo 02', case=False, na=False)) &
        (rgf['conta'].astype(str).str.fullmatch(
            r'DÍVIDA CONSOLIDADA\s*-\s*DC\s*\(I\)', case=False, na=False))
    ]
    if dc.empty:
        dc = rgf[
            (rgf['anexo'].astype(str).str.contains('Anexo 02', case=False, na=False)) &
            (rgf['conta'].astype(str).str.contains(
                r'DÍVIDA CONSOLIDADA(?!\s*LÍQUIDA)', case=False, na=False))
        ]

    rcl = rgf[
        (rgf['anexo'].astype(str).str.contains('Anexo 06', case=False, na=False)) &
        (rgf['conta'].astype(str).str.fullmatch(
            r'Receita Corrente Líquida', case=False, na=False))
    ]
    if rcl.empty:
        rcl = rgf[
            (rgf['anexo'].astype(str).str.contains('Anexo 02', case=False, na=False)) &
            (rgf['conta'].astype(str).str.contains(
                r'RECEITA CORRENTE LÍQUIDA', case=False, na=False))
        ]

    v_dc = dc['valor'].max() if not dc.empty else None
    v_rcl = rcl['valor'].max() if not rcl.empty else None
    return v_dc, v_rcl

# --- Classificação CAPAG (Indicador I) ---
def classificar_capag_endividamento(percentual):
    if percentual < 60: return "A (Excelente)"
    elif percentual <= 100: return "B (Atenção)"
    else: return "C (Crítico)"

# --- Extração de DTP/RCL (LRF) ---
def extrair_dtp_rcl(rgf):
    """Retorna (DTP, RCL) ou (None, None) se não encontrados."""
    if rgf is None:
        return None, None

    dtp = rgf[
        (rgf['anexo'].astype(str).str.contains('Anexo 06', case=False, na=False)) &
        (rgf['coluna'].astype(str).str.contains(r'VALOR|Valor', case=False, na=False)) &
        (rgf['conta'].astype(str).str.fullmatch(
            r'Despesa Total com Pessoal\s*-\s*DTP', case=False, na=False))
    ]
    rcl = rgf[
        (rgf['anexo'].astype(str).str.contains('Anexo 06', case=False, na=False)) &
        (rgf['coluna'].astype(str).str.contains(r'VALOR|Valor', case=False, na=False)) &
        (rgf['conta'].astype(str).str.fullmatch(
            r'Receita Corrente Líquida', case=False, na=False))
    ]

    v_dtp = dtp['valor'].max() if not dtp.empty else None
    v_rcl = rcl['valor'].max() if not rcl.empty else None
    return v_dtp, v_rcl

# ============================================================
# 1. RGF Bruto (Pessoal)
# ============================================================
def consultar_rgf_bruto(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: consultar_rgf_bruto(ano={ano}, cod_ibge={cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)

    rgf = obter_dados_siconfi(ano, cod_ibge)
    if rgf is None:
        return (f"Erro: dados não disponíveis para {cod_ibge} em {ano}. "
                f"O último ano fiscal fechado é {ultimo_ano_fechado()}.")

    contas_pessoal = [
        r'Despesa Total com Pessoal\s*-\s*DTP',
        r'DESPESA BRUTA COM PESSOAL',
        r'DESPESA LÍQUIDA COM PESSOAL',
        r'(-\)\s*Contribuições Previdenciárias',
        r'(-\)\s*Demais Contribuições',
        r'Receita Corrente Líquida',
    ]
    padrao = '|'.join(contas_pessoal)
    dados = rgf[rgf['conta'].astype(str).str.contains(padrao, case=False, na=False)]

    if dados.empty:
        return f"Não foram encontrados dados de pessoal para {cod_ibge} em {ano}."

    dados_limpos = (
        dados.sort_values('valor', ascending=False)
        .drop_duplicates(subset=['conta'], keep='first')
    )

    total = len(dados_limpos)
    exibir = dados_limpos[['conta', 'valor']].head(20)
    resumo = exibir.to_string(index=False)

    aviso = ""
    if total > 20:
        aviso = (f"\n\n(Exibindo 20 de {total} contas. "
                 f"Se precisar de contas específicas, pergunte por nome.)")

    return (f"Dados de pessoal do RGF para {cod_ibge} em {ano}:\n{resumo}{aviso}")

# ============================================================
# 2. Endividamento (CAPAG)
# ============================================================
def calcular_indicador_endividamento(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: calcular_indicador_endividamento(ano={ano}, cod_ibge={cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)

    rgf = obter_dados_siconfi(ano, cod_ibge)
    if rgf is None:
        return (f"Erro: dados não disponíveis para {cod_ibge} em {ano}. "
                f"O último ano fiscal fechado é {ultimo_ano_fechado()}.")

    v_dc, v_rcl = extrair_dc_rcl(rgf)
    if v_dc is None or v_rcl is None:
        return (f"Dados de DC ou RCL não encontrados para {cod_ibge} em {ano}. "
                f"Verifique se o ente publicou o RGF Anexo 02 e Anexo 06.")
    if v_rcl == 0:
        return "RCL igual a zero — impossível calcular o indicador."

    percentual = (v_dc / v_rcl) * 100
    nota = classificar_capag_endividamento(percentual)
    return (
        f"Indicador de Endividamento (CAPAG - Indicador I) para {cod_ibge} em {ano}:\n"
        f"- Dívida Consolidada Bruta (DC): R$ {v_dc:,.2f}\n"
        f"- Receita Corrente Líquida (RCL): R$ {v_rcl:,.2f}\n"
        f"- Percentual (DC/RCL): {percentual:.2f}%\n"
        f"- Classificação CAPAG: {nota}\n"
        f"- Limites: A <60%, B 60%–100%, C >100% (Portaria MF 1.583/2023)."
    )

# ============================================================
# 3. Limite de Pessoal (LRF)
# ============================================================
def calcular_limite_pessoal(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: calcular_limite_pessoal(ano={ano}, cod_ibge={cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)

    rgf = obter_dados_siconfi(ano, cod_ibge)
    if rgf is None:
        return (f"Erro: dados não disponíveis para {cod_ibge} em {ano}. "
                f"O último ano fiscal fechado é {ultimo_ano_fechado()}.")

    v_dtp, v_rcl = extrair_dtp_rcl(rgf)
    if v_dtp is None or v_rcl is None:
        return (f"Dados de DTP ou RCL não encontrados para {cod_ibge} em {ano}. "
                f"Verifique se o ente publicou o RGF Anexo 06.")
    if v_rcl == 0:
        return "RCL igual a zero — impossível calcular o indicador."

    percentual = (v_dtp / v_rcl) * 100
    status = "ACIMA do limite" if percentual > 54 else "DENTRO do limite"
    return (
        f"Despesa Total com Pessoal (LRF) para {cod_ibge} em {ano}:\n"
        f"- DTP: R$ {v_dtp:,.2f}\n"
        f"- RCL: R$ {v_rcl:,.2f}\n"
        f"- Percentual (DTP/RCL): {percentual:.2f}%\n"
        f"- Status: {status} (Limite LRF: 54% para o Executivo municipal — art. 20, III, 'b')."
    )

# ============================================================
# 4. Comparação de Indicadores
# ============================================================
def comparar_indicador(indicador: str, ano1: int, ano2: int, cod_ibge: int) -> str:
    logging.info(f"Tool: comparar_indicador({indicador}, {ano1}, {ano2}, {cod_ibge})")
    resultados = {}
    mensagens_erro = []

    for ano in [ano1, ano2]:
        rgf = obter_dados_siconfi(ano, cod_ibge)
        if rgf is None:
            resultados[ano] = None
            mensagens_erro.append(f"{ano}: dados indisponíveis (ano não fechado ou erro).")
            continue

        if indicador == "endividamento":
            v_dc, v_rcl = extrair_dc_rcl(rgf)
            if v_dc is not None and v_rcl not in (None, 0):
                resultados[ano] = (v_dc / v_rcl) * 100
            else:
                resultados[ano] = None
                mensagens_erro.append(f"{ano}: DC ou RCL não encontrados.")
        elif indicador == "pessoal":
            v_dtp, v_rcl = extrair_dtp_rcl(rgf)
            if v_dtp is not None and v_rcl not in (None, 0):
                resultados[ano] = (v_dtp / v_rcl) * 100
            else:
                resultados[ano] = None
                mensagens_erro.append(f"{ano}: DTP ou RCL não encontrados.")
        else:
            return "Indicador inválido. Use 'endividamento' ou 'pessoal'."

    resposta = f"Comparação do indicador '{indicador}' para {cod_ibge}:\n"
    for ano in [ano1, ano2]:
        if resultados[ano] is not None:
            resposta += f"- {ano}: {resultados[ano]:.2f}%\n"
        else:
            resposta += f"- {ano}: Indisponível\n"

    if resultados[ano1] is not None and resultados[ano2] is not None:
        variacao = resultados[ano2] - resultados[ano1]
        direcao = "aumentou" if variacao > 0 else "diminuiu"
        resposta += f"\nVariação: {variacao:+.2f} p.p. (o indicador {direcao})."

    if mensagens_erro:
        resposta += "\n\nDetalhes:\n- " + "\n- ".join(mensagens_erro)

    return resposta

# ============================================================
# 5. Precatórios (RGF Anexo 02)
# ============================================================
def consultar_precatorios(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: consultar_precatorios(ano={ano}, cod_ibge={cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)

    rgf = obter_dados_siconfi(ano, cod_ibge)
    if rgf is None:
        return (f"Erro: dados não disponíveis para {cod_ibge} em {ano}. "
                f"O último ano fiscal fechado é {ultimo_ano_fechado()}.")

    base02 = rgf[rgf['anexo'].astype(str).str.contains('Anexo 02', case=False, na=False)]
    prec = base02[base02['conta'].astype(str).str.contains('Precatór', case=False, na=False)]

    if prec.empty:
        return (f"Não foram encontrados dados de precatórios para {cod_ibge} "
                f"em {ano} no RGF Anexo 02.")

    prec_limpo = (
        prec.sort_values('valor', ascending=False)
        .drop_duplicates(subset=['conta'], keep='first')
    )
    prec_limpo = prec_limpo.assign(valor_abs=prec_limpo['valor'].abs())

    total = prec_limpo['valor_abs'].sum()
    linhas = "\n".join(
        f"  - {row['conta']}: R$ {row['valor_abs']:,.2f}"
        for _, row in prec_limpo.iterrows()
    )
    return (
        f"Precatórios — RGF Anexo 02 ({cod_ibge}, {ano}):\n"
        f"{linhas}\n"
        f"  TOTAL: R$ {total:,.2f}\n\n"
        f"Nota: precatórios são passivo e compõem a Dívida Consolidada "
        f"(Manual de Análise Fiscal 2026, seção 2.2.6.2)."
    )

# ============================================================
# 6. Restos a Pagar (RGF Anexo 02)
# ============================================================
def consultar_restos_a_pagar(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: consultar_restos_a_pagar(ano={ano}, cod_ibge={cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)

    rgf = obter_dados_siconfi(ano, cod_ibge)
    if rgf is None:
        return (f"Erro: dados não disponíveis para {cod_ibge} em {ano}. "
                f"O último ano fiscal fechado é {ultimo_ano_fechado()}.")

    base02 = rgf[rgf['anexo'].astype(str).str.contains('Anexo 02', case=False, na=False)]
    rap = base02[base02['conta'].astype(str).str.contains('Restos a Pagar', case=False, na=False)]

    if rap.empty:
        return (f"Não foram encontrados dados de Restos a Pagar para {cod_ibge} "
                f"em {ano} no RGF Anexo 02.")

    rap_limpo = (
        rap.sort_values('valor', ascending=False)
        .drop_duplicates(subset=['conta'], keep='first')
    )
    rap_limpo = rap_limpo.assign(valor_abs=rap_limpo['valor'].abs())

    total = rap_limpo['valor_abs'].sum()
    linhas = "\n".join(
        f"  - {row['conta']}: R$ {row['valor_abs']:,.2f}"
        for _, row in rap_limpo.iterrows()
    )
    return (
        f"Restos a Pagar — RGF Anexo 02 ({cod_ibge}, {ano}):\n"
        f"{linhas}\n"
        f"  TOTAL: R$ {total:,.2f}\n\n"
        f"Nota: RAP processados são dedução da Dívida Consolidada Líquida "
        f"(Manual de Análise Fiscal 2026, seção 2.2.6.2)."
    )

# ============================================================
# 7. Dívida Detalhada (RGF Anexo 02)
# ============================================================
def consultar_divida_detalhada(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: consultar_divida_detalhada(ano={ano}, cod_ibge={cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)

    rgf = obter_dados_siconfi(ano, cod_ibge)
    if rgf is None:
        return (f"Erro: dados não disponíveis para {cod_ibge} em {ano}. "
                f"O último ano fiscal fechado é {ultimo_ano_fechado()}.")

    base02 = rgf[rgf['anexo'].astype(str).str.contains('Anexo 02', case=False, na=False)]
    contas_divida = [
        r'DÍVIDA CONSOLIDADA\s*-\s*DC\s*\(I\)',
        r'DÍVIDA CONSOLIDADA LÍQUIDA\s*\(DCL\)',
        r'Dívida Mobiliária',
        r'Dívida Contratual',
        r'Parcelamento e Renegociação de Dívidas',
        r'Precatór',
        r'Outras Dívidas',
        r'Disponibilidade de Caixa',
        r'Havere[s]? Financeiro',
        r'Restos a Pagar Processados',
    ]
    padrao = '|'.join(contas_divida)
    div = base02[base02['conta'].astype(str).str.contains(padrao, case=False, na=False)]

    if div.empty:
        return (f"Não foram encontrados dados de dívida para {cod_ibge} "
                f"em {ano} no RGF Anexo 02.")

    div_limpo = (
        div.sort_values('valor', ascending=False)
        .drop_duplicates(subset=['conta'], keep='first')
    )
    div_limpo = div_limpo.assign(valor_abs=div_limpo['valor'].abs())

    linhas = "\n".join(
        f"  - {row['conta']}: R$ {row['valor_abs']:,.2f}"
        for _, row in div_limpo.iterrows()
    )
    return (
        f"Dívida detalhada — RGF Anexo 02 ({cod_ibge}, {ano}):\n"
        f"{linhas}\n\n"
        f"Nota: DC e DCL são conceitos distintos; DCL = DC − Disponibilidade "
        f"de Caixa − RAP Processados (Manual de Análise Fiscal 2026, seção 2.2.6.2)."
    )

# ============================================================
# 8. Balanço Patrimonial (DCA)
# ============================================================
def consultar_balanco_patrimonial(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: consultar_balanco_patrimonial(ano={ano}, cod_ibge={cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)

    try:
        from siconfipy import get_annual_acc
        dca = get_annual_acc(year=[ano], cod=cod_ibge)
    except Exception as e:
        return f"Erro ao acessar DCA: {e}"

    contas_chave = {
        'P1.0.0.0.0.00.00': 'Ativo Total',
        'P1.1.0.0.0.00.00': 'Ativo Circulante',
        'P1.2.0.0.0.00.00': 'Ativo Não Circulante',
        'P2.0.0.0.0.00.00': 'Passivo + PL',
        'P2.1.0.0.0.00.00': 'Passivo Circulante',
        'P2.2.0.0.0.00.00': 'Passivo Não Circulante',
        'P2.3.0.0.0.00.00': 'Patrimônio Líquido',
    }
    linhas = []
    for cod, nome in contas_chave.items():
        sel = dca[dca['cod_conta'] == cod]
        if not sel.empty:
            v = sel['valor'].max()
            linhas.append(f"  - {nome}: R$ {v:,.2f}")

    if not linhas:
        return f"Não foram encontradas contas do balanço patrimonial para {cod_ibge} em {ano}."
    return f"Balanço Patrimonial (DCA) — {cod_ibge}, {ano}:\n" + "\n".join(linhas)

# ============================================================
# 9. Receitas vs Despesas (RREO Anexo 01)
# ============================================================
def consultar_receitas_despesas(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: consultar_receitas_despesas(ano={ano}, cod_ibge={cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)

    try:
        from siconfipy import get_budget
        rreo = get_budget(year=[ano], period=[6], cod=cod_ibge)
    except Exception as e:
        return f"Erro ao acessar RREO: {e}"

    rec = rreo[
        (rreo['anexo'].astype(str).str.contains('Anexo 01', case=False, na=False)) &
        (rreo['coluna'].astype(str).str.contains('Até o Bimestre', case=False, na=False)) &
        (rreo['conta'].astype(str).str.fullmatch(
            r'RECEITAS \(EXCETO INTRA-ORÇAMENTÁRIAS\)\s*\(I\)', case=False, na=False))
    ]
    desp = rreo[
        (rreo['anexo'].astype(str).str.contains('Anexo 01', case=False, na=False)) &
        (rreo['coluna'].astype(str).str.contains(
            r'DESPESAS EMPENHADAS ATÉ O BIMESTRE', case=False, na=False)) &
        (rreo['conta'].astype(str).str.fullmatch(
            r'DESPESAS \(EXCETO INTRA-ORÇAMENTÁRIAS\)\s*\(VIII\)', case=False, na=False))
    ]

    v_rec = rec['valor'].max() if not rec.empty else None
    v_desp = desp['valor'].max() if not desp.empty else None

    if v_rec is None and v_desp is None:
        return f"Receitas/Despesas não encontradas para {cod_ibge} em {ano}."
    resultado = (v_rec or 0) - (v_desp or 0)
    sinal = "superávit" if resultado >= 0 else "déficit"
    return (
        f"Receitas vs Despesas (RREO Anexo 01) — {cod_ibge}, {ano}:\n"
        f"  - Receitas arrecadadas: R$ {v_rec:,.2f}\n"
        f"  - Despesas empenhadas: R$ {v_desp:,.2f}\n"
        f"  - Resultado: R$ {resultado:,.2f} ({sinal})"
    )

# ============================================================
# 10. Liquidez Corrente (DCA)
# ============================================================
def consultar_liquidez(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: consultar_liquidez(ano={ano}, cod_ibge={cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)

    try:
        from siconfipy import get_annual_acc
        dca = get_annual_acc(year=[ano], cod=cod_ibge)
    except Exception as e:
        return f"Erro ao acessar DCA: {e}"

    ac = dca[dca['cod_conta'] == 'P1.1.0.0.0.00.00']['valor'].max()
    pc = dca[dca['cod_conta'] == 'P2.1.0.0.0.00.00']['valor'].max()
    if ac is None or pc is None or pc == 0:
        return f"Ativo/Passivo Circulante não encontrados para {cod_ibge} em {ano}."
    lc = ac / pc
    status = "solvente" if lc >= 1 else "insolvente"
    return (
        f"Liquidez Corrente (DCA) — {cod_ibge}, {ano}:\n"
        f"  - Ativo Circulante: R$ {ac:,.2f}\n"
        f"  - Passivo Circulante: R$ {pc:,.2f}\n"
        f"  - Índice: {lc:.2f} ({status})"
    )

# ============================================================
# 11. Composição das Receitas (RREO Anexo 01)
# ============================================================
def consultar_composicao_receitas(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: consultar_composicao_receitas(ano={ano}, cod_ibge={cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)

    try:
        from siconfipy import get_budget
        rreo = get_budget(year=[ano], period=[6], cod=cod_ibge)
    except Exception as e:
        return f"Erro ao acessar RREO: {e}"

    categorias = {
        'Receitas Tributárias': r'RECEITAS TRIBUTÁRIAS',
        'Contribuições': r'CONTRIBUIÇÕES',
        'Receitas Patrimoniais': r'RECEITA PATRIMONIAL',
        'Receitas de Serviços': r'RECEITAS DE SERVIÇOS',
        'Transferências Correntes': r'TRANSFERÊNCIAS CORRENTES',
        'Outras Receitas Correntes': r'OUTRAS RECEITAS CORRENTES',
        'Operações de Crédito': r'OPERAÇÕES DE CRÉDITO',
        'Alienação de Bens': r'ALIENAÇÃO DE BENS',
        'Transferências de Capital': r'TRANSFERÊNCIAS DE CAPITAL',
    }
    base = rreo[
        (rreo['anexo'].astype(str).str.contains('Anexo 01', case=False, na=False)) &
        (rreo['coluna'].astype(str).str.contains('Até o Bimestre', case=False, na=False))
    ]
    linhas = []
    for nome, padrao in categorias.items():
        sel = base[base['conta'].astype(str).str.fullmatch(padrao, case=False, na=False)]
        if not sel.empty:
            v = sel['valor'].max()
            linhas.append(f"  - {nome}: R$ {v:,.2f}")
    if not linhas:
        return f"Composição de receitas não encontrada para {cod_ibge} em {ano}."
    return f"Composição das Receitas (RREO Anexo 01) — {cod_ibge}, {ano}:\n" + "\n".join(linhas)

# ============================================================
# 12. Despesas por Função (RREO Anexo 02)
# ============================================================
def consultar_despesas_por_funcao(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: consultar_despesas_por_funcao(ano={ano}, cod_ibge={cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)

    try:
        from siconfipy import get_budget
        rreo = get_budget(year=[ano], period=[6], cod=cod_ibge)
    except Exception as e:
        return f"Erro ao acessar RREO: {e}"

    funcoes = ['Educação', 'Saúde', 'Assistência Social', 'Urbanismo',
               'Saneamento', 'Administração', 'Encargos Especiais',
               'Segurança Pública', 'Transporte', 'Cultura']
    base = rreo[
        (rreo['anexo'].astype(str).str.contains('Anexo 02', case=False, na=False)) &
        (rreo['coluna'].astype(str).str.contains(
            r'DESPESAS EMPENHADAS ATÉ O BIMESTRE', case=False, na=False))
    ]
    linhas = []
    for f in funcoes:
        padrao = rf'^\s*(\d+\s*[-\.]?\s*)?{re.escape(f)}\s*$'
        sel = base[base['conta'].astype(str).str.match(padrao, case=False, na=False)]
        if not sel.empty:
            v = sel['valor'].max()
            linhas.append(f"  - {f}: R$ {v:,.2f}")
    if not linhas:
        return f"Despesas por função não encontradas para {cod_ibge} em {ano}."
    return f"Despesas por Função (RREO Anexo 02) — {cod_ibge}, {ano}:\n" + "\n".join(linhas)

# ============================================================
# 13. Investimentos (RREO Anexo 01, grupo 4)
# ============================================================
def consultar_investimentos(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: consultar_investimentos(ano={ano}, cod_ibge={cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)

    try:
        from siconfipy import get_budget
        rreo = get_budget(year=[ano], period=[6], cod=cod_
