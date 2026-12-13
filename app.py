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
@st.cache_data(ttl=86400)  # Armazena em cache por 24 horas (86400 segundos)
def get_estados() -> dict[str, int]:
    url = "https://servicodados.ibge.gov.br/api/v1/localidades/estados"
    try:
        res = requests.get(url, timeout=10)
        res.raise_for_status()
        estados = sorted(res.json(), key=lambda x: x["sigla"])
        return {e["sigla"]: e["id"] for e in estados}
    except requests.RequestException as e:
        st.error(f"Erro ao buscar estados: {e}")
        return {}

@st.cache_data(ttl=86400)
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
    
    # Filtro base: Anexo 01, coluna "Até o Bimestre"
    base = rreo[
        (rreo['anexo'].astype(str).str.contains('Anexo 01', case=False, na=False)) &
        (rreo['coluna'].astype(str).str.contains('Até o Bimestre', case=False, na=False))
    ]
    
    linhas = []
    for nome, padrao in categorias.items():
        # Usar contains em vez de fullmatch para tolerar prefixos/sufixos
        sel = base[base['conta'].astype(str).str.contains(padrao, case=False, na=False, regex=True)]
        if not sel.empty:
            v = sel['valor'].max()
            linhas.append(f"  - {nome}: R$ {v:,.2f}")
        else:
            linhas.append(f"  - {nome}: N/D (não encontrado)")
            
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
        rreo = get_budget(year=[ano], period=[6], cod=cod_ibge)
    except Exception as e:
        return f"Erro ao acessar RREO: {e}"

    sel = rreo[
        (rreo['anexo'].astype(str).str.contains('Anexo 01', case=False, na=False)) &
        (rreo['coluna'].astype(str).str.contains(
            r'DESPESAS EMPENHADAS ATÉ O BIMESTRE', case=False, na=False)) &
        (rreo['conta'].astype(str).str.fullmatch(
            r'INVESTIMENTOS', case=False, na=False))
    ]
    if sel.empty:
        return f"Investimentos não encontrados para {cod_ibge} em {ano}."
    v = sel['valor'].max()
    return f"Investimentos (grupo 4, RREO Anexo 01) — {cod_ibge}, {ano}: R$ {v:,.2f}"

# ============================================================
# 14. Resultado Primário (RREO Anexo 01)
# ============================================================
def calcular_resultado_primario(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: calcular_resultado_primario(ano={ano}, cod_ibge={cod_ibge})")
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
    ]['valor'].max()
    desp = rreo[
        (rreo['anexo'].astype(str).str.contains('Anexo 01', case=False, na=False)) &
        (rreo['coluna'].astype(str).str.contains(
            r'DESPESAS EMPENHADAS ATÉ O BIMESTRE', case=False, na=False)) &
        (rreo['conta'].astype(str).str.fullmatch(
            r'DESPESAS \(EXCETO INTRA-ORÇAMENTÁRIAS\)\s*\(VIII\)', case=False, na=False))
    ]['valor'].max()

    if rec is None or desp is None:
        return f"Receitas/Despesas não encontradas para {cod_ibge} em {ano}."

    desp_fin = rreo[
        (rreo['anexo'].astype(str).str.contains('Anexo 01', case=False, na=False)) &
        (rreo['coluna'].astype(str).str.contains(
            r'DESPESAS EMPENHADAS ATÉ O BIMESTRE', case=False, na=False)) &
        (rreo['conta'].astype(str).str.contains(
            r'JUROS E ENCARGOS DA DÍVIDA|AMORTIZAÇÃO DA DÍVIDA', case=False, na=False))
    ]['valor'].max() or 0

    resultado = (rec - desp_fin) - (desp - desp_fin)  # simplificação
    return (
        f"Resultado Primário (RREO Anexo 01) — {cod_ibge}, {ano}:\n"
        f"  - Receitas: R$ {rec:,.2f}\n"
        f"  - Despesas (excl. financeiras): R$ {desp - desp_fin:,.2f}\n"
        f"  - Resultado Primário: R$ {resultado:,.2f}\n"
        f"  Nota: cálculo simplificado; a metodologia completa exige "
        f"excluir receitas financeiras (MDF 14ª ed., p. 264)."
    )

# ============================================================
# 15. Relatório Completo (14 indicadores — série histórica)
# ============================================================
def gerar_relatorio_completo(ano_inicial: int, ano_final: int, cod_ibge: int) -> str:
    """Gera um relatório completo com os 14 indicadores fiscais, ano a ano."""
    logging.info(f"Tool: gerar_relatorio_completo({ano_inicial}-{ano_final}, {cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)

    anos = list(range(ano_inicial, ano_final + 1))
    try:
        from siconfipy import get_fiscal, get_budget, get_annual_acc
        rgf = get_fiscal(year=anos, period=[3], cod=cod_ibge)
        rreo = get_budget(year=anos, period=[6], cod=cod_ibge)
        dca = get_annual_acc(year=anos, cod=cod_ibge)
    except Exception as e:
        return f"Erro na extração: {e}"

    # ---------- Função auxiliar para extrair valor de um ano específico ----------
    def _valor_ano(df, regex_conta, regex_coluna=None):
        if df is None or df.empty:
            return None
        filtro = df['conta'].astype(str).str.contains(regex_conta, case=False, na=False)
        if regex_coluna:
            filtro &= df['coluna'].astype(str).str.contains(regex_coluna, case=False, na=False)
        sel = df[filtro]
        return sel['valor'].max() if not sel.empty else None

    # ---------- Dicionário para armazenar os resultados por ano ----------
    resultados = {ano: {} for ano in anos}

    for ano in anos:
        # 1. Balanço Patrimonial (DCA)
        for cod, nome in {
            'P1.0.0.0.0.00.00': 'Ativo Total',
            'P1.1.0.0.0.00.00': 'Ativo Circulante',
            'P2.1.0.0.0.00.00': 'Passivo Circulante',
            'P2.3.0.0.0.00.00': 'Patrimônio Líquido',
        }.items():
            v = dca[(dca['cod_conta'] == cod) & (dca['exercicio'] == ano)]['valor'].max()
            resultados[ano][nome] = v

        # 2. Receitas vs Despesas (RREO Anexo 01)
        rec = _valor_ano(rreo[rreo['exercicio'] == ano],
                         r'RECEITAS \(EXCETO INTRA-ORÇAMENTÁRIAS\)\s*\(I\)',
                         'Até o Bimestre')
        desp = _valor_ano(rreo[rreo['exercicio'] == ano],
                          r'DESPESAS \(EXCETO INTRA-ORÇAMENTÁRIAS\)\s*\(VIII\)',
                          'DESPESAS EMPENHADAS ATÉ O BIMESTRE')
        resultados[ano]['Receitas'] = rec
        resultados[ano]['Despesas'] = desp
        resultados[ano]['Resultado Orçamentário'] = (rec or 0) - (desp or 0)

        # 3-4. DC e DCL (RGF Anexo 02)
        v_dc = _valor_ano(rgf[rgf['exercicio'] == ano],
                          r'DÍVIDA CONSOLIDADA\s*-\s*DC\s*\(I\)', 'Até o 3º')
        v_dcl = _valor_ano(rgf[rgf['exercicio'] == ano],
                           r'DÍVIDA CONSOLIDADA LÍQUIDA\s*\(DCL\)', 'Até o 3º')
        resultados[ano]['DC'] = v_dc
        resultados[ano]['DCL'] = v_dcl

        # 5. Valores não integrantes da DC
        resultados[ano]['Passivo Atuarial'] = _valor_ano(
            rgf[rgf['exercicio'] == ano], 'Passivo Atuarial', 'Até o 3º')
        resultados[ano]['RP Não Processados'] = _valor_ano(
            rgf[rgf['exercicio'] == ano], 'RP Não-Processados', 'Até o 3º')

        # 6. Precatórios
        prec = rgf[
            (rgf['exercicio'] == ano) &
            (rgf['conta'].astype(str).str.contains('Precatór', case=False, na=False))
        ]
        resultados[ano]['Precatórios'] = prec['valor'].abs().sum() if not prec.empty else None

        # 7. Restos a Pagar
        rap = rgf[
            (rgf['exercicio'] == ano) &
            (rgf['conta'].astype(str).str.contains('Restos a Pagar', case=False, na=False))
        ]
        resultados[ano]['RAP'] = rap['valor'].abs().sum() if not rap.empty else None

        # 8. DTP / RCL
        v_dtp = _valor_ano(rgf[rgf['exercicio'] == ano],
                           r'Despesa Total com Pessoal\s*-\s*DTP', 'VALOR')
        v_rcl = _valor_ano(rgf[rgf['exercicio'] == ano],
                           r'Receita Corrente Líquida', 'VALOR')
        resultados[ano]['DTP'] = v_dtp
        resultados[ano]['RCL'] = v_rcl
        resultados[ano]['DTP/RCL'] = (v_dtp / v_rcl * 100) if v_dtp and v_rcl else None

        # 9. Liquidez Corrente
        ac = dca[(dca['cod_conta'] == 'P1.1.0.0.0.00.00') & (dca['exercicio'] == ano)]['valor'].max()
        pc = dca[(dca['cod_conta'] == 'P2.1.0.0.0.00.00') & (dca['exercicio'] == ano)]['valor'].max()
        resultados[ano]['Liquidez'] = (ac / pc) if ac and pc else None

        # 10. Composição das Receitas
        for nome, padrao in {
            'Tributárias': r'RECEITAS TRIBUTÁRIAS',
            'Transferências': r'TRANSFERÊNCIAS CORRENTES',
            'Contribuições': r'CONTRIBUIÇÕES',
        }.items():
            v = _valor_ano(rreo[rreo['exercicio'] == ano], padrao, 'Até o Bimestre')
            resultados[ano][f'Receita {nome}'] = v

        # 11. Despesas por Função
        for f in ['Educação', 'Saúde', 'Administração']:
            padrao = rf'^\s*(\d+\s*[-\.]?\s*)?{re.escape(f)}\s*$'
            sel = rreo[
                (rreo['exercicio'] == ano) &
                (rreo['anexo'].astype(str).str.contains('Anexo 02', case=False, na=False)) &
                (rreo['coluna'].astype(str).str.contains('DESPESAS EMPENHADAS', case=False, na=False)) &
                (rreo['conta'].astype(str).str.match(padrao, case=False, na=False))
            ]
            resultados[ano][f'Despesa {f}'] = sel['valor'].max() if not sel.empty else None

        # 12. Investimentos
        resultados[ano]['Investimentos'] = _valor_ano(
            rreo[rreo['exercicio'] == ano], 'INVESTIMENTOS', 'DESPESAS EMPENHADAS')

        # 13. Endividamento (DC/RCL e DCL/RCL)
        resultados[ano]['DC/RCL'] = (v_dc / v_rcl * 100) if v_dc and v_rcl else None
        resultados[ano]['DCL/RCL'] = (v_dcl / v_rcl * 100) if v_dcl and v_rcl else None

        # 14. Resultado Primário
        desp_fin = _valor_ano(
            rreo[rreo['exercicio'] == ano],
            r'JUROS E ENCARGOS DA DÍVIDA|AMORTIZAÇÃO DA DÍVIDA',
            'DESPESAS EMPENHADAS')
        resultados[ano]['Resultado Primário'] = (
            (rec or 0) - (desp or 0) + (desp_fin or 0)
        )

    # ---------- Montagem do relatório (tabela ano a ano) ----------
    def fmt(v, tipo='moeda'):
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return "N/D"
        if tipo == 'pct':
            return f"{v:.2f}%"
        if tipo == 'idx':
            return f"{v:.2f}"
        return f"R$ {v:,.2f}"

    # Cabeçalho da tabela
    cabecalho = (
        f"{'Ano':<6} | {'Receitas':>15} | {'Despesas':>15} | {'Result. Prim.':>15} | "
        f"{'DC':>12} | {'DCL':>12} | {'DTP/RCL':>8} | {'Liquidez':>8} | "
        f"{'DC/RCL':>8} | {'DCL/RCL':>8}"
    )
    linhas = [f"RELATÓRIO FISCAL COMPLETO — IBGE {cod_ibge} — {ano_inicial}–{ano_final}", "",
              "1. SÉRIE HISTÓRICA DOS PRINCIPAIS INDICADORES", cabecalho,
              "-" * len(cabecalho)]

    for ano in anos:
        r = resultados[ano]
        linhas.append(
            f"{ano:<6} | {fmt(r.get('Receitas')):>15} | {fmt(r.get('Despesas')):>15} | "
            f"{fmt(r.get('Resultado Primário')):>15} | "
            f"{fmt(r.get('DC')):>12} | {fmt(r.get('DCL')):>12} | "
            f"{fmt(r.get('DTP/RCL'), 'pct'):>8} | {fmt(r.get('Liquidez'), 'idx'):>8} | "
            f"{fmt(r.get('DC/RCL'), 'pct'):>8} | {fmt(r.get('DCL/RCL'), 'pct'):>8}"
        )

    # Detalhamento por ano (opcional, mas útil para o LLM)
    linhas.append("\n2. DETALHAMENTO POR ANO")
    for ano in anos:
        r = resultados[ano]
        linhas.append(f"\n--- {ano} ---")
        linhas.append(f"  Balanço: Ativo Total={fmt(r.get('Ativo Total'))}, "
                      f"PL={fmt(r.get('Patrimônio Líquido'))}")
        linhas.append(f"  Precatórios: {fmt(r.get('Precatórios'))} | "
                      f"RAP: {fmt(r.get('RAP'))} | "
                      f"Passivo Atuarial: {fmt(r.get('Passivo Atuarial'))}")
        linhas.append(f"  Receitas Tributárias: {fmt(r.get('Receita Tributárias'))} | "
                      f"Transferências: {fmt(r.get('Receita Transferências'))}")
        linhas.append(f"  Despesas: Educação={fmt(r.get('Despesa Educação'))}, "
                      f"Saúde={fmt(r.get('Despesa Saúde'))}, "
                      f"Investimentos={fmt(r.get('Investimentos'))}")

    return "\n".join(linhas)

# ============================================================
# 16. Relatório Completo (14 indicadores)
# ============================================================
def gerar_resumo_fiscal(ano_inicial: int, ano_final: int, cod_ibge: int) -> str:
    logging.info(f"Tool: gerar_relatorio_completo({ano_inicial}-{ano_final}, {cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)

    anos = list(range(ano_inicial, ano_final + 1))
    try:
        from siconfipy import get_fiscal, get_budget, get_annual_acc
        rgf = get_fiscal(year=anos, period=[3], cod=cod_ibge)
        rreo = get_budget(year=anos, period=[6], cod=cod_ibge)
        dca = get_annual_acc(year=anos, cod=cod_ibge)
    except Exception as e:
        return f"Erro na extração: {e}"

    # ---------- 1. Balanço Patrimonial ----------
    contas_bal = {
        'Ativo Total': 'P1.0.0.0.0.00.00',
        'Ativo Circulante': 'P1.1.0.0.0.00.00',
        'Passivo Circulante': 'P2.1.0.0.0.00.00',
        'Patrimônio Líquido': 'P2.3.0.0.0.00.00',
    }
    balanco = {}
    for nome, cod in contas_bal.items():
        v = dca[dca['cod_conta'] == cod]['valor'].max()
        balanco[nome] = v

    # ---------- 2. Receitas vs Despesas ----------
    rec = rreo[
        (rreo['anexo'].astype(str).str.contains('Anexo 01', case=False, na=False)) &
        (rreo['coluna'].astype(str).str.contains('Até o Bimestre', case=False, na=False)) &
        (rreo['conta'].astype(str).str.fullmatch(
            r'RECEITAS \(EXCETO INTRA-ORÇAMENTÁRIAS\)\s*\(I\)', case=False, na=False))
    ]['valor'].max()
    desp = rreo[
        (rreo['anexo'].astype(str).str.contains('Anexo 01', case=False, na=False)) &
        (rreo['coluna'].astype(str).str.contains('DESPESAS EMPENHADAS ATÉ O BIMESTRE', case=False, na=False)) &
        (rreo['conta'].astype(str).str.fullmatch(
            r'DESPESAS \(EXCETO INTRA-ORÇAMENTÁRIAS\)\s*\(VIII\)', case=False, na=False))
    ]['valor'].max()

    # ---------- 3-4. DC e DCL ----------
    v_dc, v_rcl = extrair_dc_rcl(rgf)
    base02 = rgf[rgf['anexo'].astype(str).str.contains('Anexo 02', case=False, na=False)]
    dcl_sel = base02[base02['conta'].astype(str).str.contains(
        r'DÍVIDA CONSOLIDADA LÍQUIDA', case=False, na=False)]
    v_dcl = dcl_sel['valor'].max() if not dcl_sel.empty else None

    # ---------- 5. Valores não integrantes da DC ----------
    passivo_atuarial = base02[base02['conta'].astype(str).str.contains(
        'Passivo Atuarial', case=False, na=False)]['valor'].max()
    rp_np = base02[base02['conta'].astype(str).str.contains(
        'RP Não-Processados', case=False, na=False)]['valor'].max()

    # ---------- 6. Precatórios ----------
    prec = base02[base02['conta'].astype(str).str.contains('Precatór', case=False, na=False)]
    v_prec = prec['valor'].abs().sum() if not prec.empty else None

    # ---------- 7. Restos a Pagar ----------
    rap = base02[base02['conta'].astype(str).str.contains('Restos a Pagar', case=False, na=False)]
    v_rap = rap['valor'].abs().sum() if not rap.empty else None

    # ---------- 8. DTP / RCL ----------
    v_dtp, _ = extrair_dtp_rcl(rgf)
    dtp_rcl = (v_dtp / v_rcl * 100) if v_dtp and v_rcl else None

    # ---------- 9. Liquidez Corrente ----------
    ac = dca[dca['cod_conta'] == 'P1.1.0.0.0.00.00']['valor'].max()
    pc = dca[dca['cod_conta'] == 'P2.1.0.0.0.00.00']['valor'].max()
    lc = (ac / pc) if ac and pc else None

    # ---------- 10. Composição das Receitas ----------
        # ---------- 10. Composição das Receitas ----------
    cats = {
        'Tributárias': r'RECEITAS TRIBUTÁRIAS',
        'Transferências': r'TRANSFERÊNCIAS CORRENTES',
        'Contribuições': r'CONTRIBUIÇÕES',
    }
    comp_rec = {}
    for nome, padrao in cats.items():
        sel = rreo[
            (rreo['anexo'].astype(str).str.contains('Anexo 01', case=False, na=False)) &
            (rreo['coluna'].astype(str).str.contains('Até o Bimestre', case=False, na=False)) &
            (rreo['conta'].astype(str).str.contains(padrao, case=False, na=False, regex=True))
        ]
        if not sel.empty:
            comp_rec[nome] = sel['valor'].max()
        else:
            comp_rec[nome] = None

    # ---------- 11. Despesas por Função ----------
    funcs = ['Educação', 'Saúde', 'Administração']
    desp_func = {}
    for f in funcs:
        padrao = rf'^\s*(\d+\s*[-\.]?\s*)?{re.escape(f)}\s*$'
        v = rreo[
            (rreo['anexo'].astype(str).str.contains('Anexo 02', case=False, na=False)) &
            (rreo['coluna'].astype(str).str.contains('DESPESAS EMPENHADAS ATÉ O BIMESTRE', case=False, na=False)) &
            (rreo['conta'].astype(str).str.match(padrao, case=False, na=False))
        ]['valor'].max()
        desp_func[f] = v

    # ---------- 12. Investimentos ----------
    v_inv = rreo[
        (rreo['anexo'].astype(str).str.contains('Anexo 01', case=False, na=False)) &
        (rreo['coluna'].astype(str).str.contains('DESPESAS EMPENHADAS ATÉ O BIMESTRE', case=False, na=False)) &
        (rreo['conta'].astype(str).str.fullmatch('INVESTIMENTOS', case=False, na=False))
    ]['valor'].max()

    # ---------- 13. Endividamento (DC/RCL e DCL/RCL) ----------
    dc_rcl = (v_dc / v_rcl * 100) if v_dc and v_rcl else None
    dcl_rcl = (v_dcl / v_rcl * 100) if v_dcl and v_rcl else None

    # ---------- 14. Resultado Primário ----------
    desp_fin = rreo[
        (rreo['anexo'].astype(str).str.contains('Anexo 01', case=False, na=False)) &
        (rreo['coluna'].astype(str).str.contains('DESPESAS EMPENHADAS ATÉ O BIMESTRE', case=False, na=False)) &
        (rreo['conta'].astype(str).str.contains('JUROS E ENCARGOS DA DÍVIDA|AMORTIZAÇÃO DA DÍVIDA', case=False, na=False))
    ]['valor'].max() or 0
    resultado_primario = (rec or 0) - (desp or 0) + desp_fin

    # ---------- Montagem do relatório ----------
    def fmt(v):
        return f"R$ {v:,.2f}" if v is not None else "N/D"

    relatorio = f"""
RELATÓRIO FISCAL COMPLETO — IBGE {cod_ibge} — {ano_inicial}–{ano_final}

1. BALANÇO PATRIMONIAL (DCA)
   - Ativo Total: {fmt(balanco.get('Ativo Total'))}
   - Ativo Circulante: {fmt(balanco.get('Ativo Circulante'))}
   - Passivo Circulante: {fmt(balanco.get('Passivo Circulante'))}
   - Patrimônio Líquido: {fmt(balanco.get('Patrimônio Líquido'))}

2. RECEITAS VS DESPESAS (RREO Anexo 01)
   - Receitas arrecadadas: {fmt(rec)}
   - Despesas empenhadas: {fmt(desp)}
   - Resultado: {fmt((rec or 0) - (desp or 0))}

3. DÍVIDA CONSOLIDADA BRUTA (RGF Anexo 02)
   - DC: {fmt(v_dc)}

4. DÍVIDA CONSOLIDADA LÍQUIDA (RGF Anexo 02)
   - DCL: {fmt(v_dcl)}

5. VALORES NÃO INTEGRANTES DA DC
   - Passivo Atuarial: {fmt(passivo_atuarial)}
   - RP Não Processados: {fmt(rp_np)}

6. PRECATÓRIOS (RGF Anexo 02)
   - Total: {fmt(v_prec)}

7. RESTOS A PAGAR (RGF Anexo 02)
   - Total: {fmt(v_rap)}

8. DESPESA DE PESSOAL / RCL (RGF Anexo 06)
   - DTP/RCL: {f'{dtp_rcl:.2f}%' if dtp_rcl else 'N/D'} (Limite LRF: 54%)

9. LIQUIDEZ CORRENTE (DCA)
   - LC: {f'{lc:.2f}' if lc else 'N/D'} (Solvência: > 1)

10. COMPOSIÇÃO DAS RECEITAS (RREO Anexo 01)
    - Tributárias: {fmt(comp_rec.get('Tributárias'))}
    - Transferências: {fmt(comp_rec.get('Transferências'))}
    - Contribuições: {fmt(comp_rec.get('Contribuições'))}

11. DESPESAS POR FUNÇÃO (RREO Anexo 02)
    - Educação: {fmt(desp_func.get('Educação'))}
    - Saúde: {fmt(desp_func.get('Saúde'))}
    - Administração: {fmt(desp_func.get('Administração'))}

12. INVESTIMENTOS (RREO Anexo 01)
    - Total: {fmt(v_inv)}

13. ENDIVIDAMENTO (CAPAG)
    - DC/RCL: {f'{dc_rcl:.2f}%' if dc_rcl else 'N/D'} (Limite: 120%)
    - DCL/RCL: {f'{dcl_rcl:.2f}%' if dcl_rcl else 'N/D'}

14. RESULTADO PRIMÁRIO (RREO Anexo 01)
    - Resultado: {fmt(resultado_primario)}

FIM DO RELATÓRIO.
"""
    return relatorio

# --- Registro das Ferramentas ---
TOOLS = {
    # Ferramentas originais
    "consultar_rgf_bruto": {"func": consultar_rgf_bruto},
    "calcular_indicador_endividamento": {"func": calcular_indicador_endividamento},
    "calcular_limite_pessoal": {"func": calcular_limite_pessoal},
    "comparar_indicador": {"func": comparar_indicador},
    # Ferramentas de dívida (RGF Anexo 02)
    "consultar_precatorios": {"func": consultar_precatorios},
    "consultar_restos_a_pagar": {"func": consultar_restos_a_pagar},
    "consultar_divida_detalhada": {"func": consultar_divida_detalhada},
    # Ferramentas de escopo ampliado
    "consultar_balanco_patrimonial": {"func": consultar_balanco_patrimonial},
    "consultar_receitas_despesas": {"func": consultar_receitas_despesas},
    "consultar_liquidez": {"func": consultar_liquidez},
    "consultar_composicao_receitas": {"func": consultar_composicao_receitas},
    "consultar_despesas_por_funcao": {"func": consultar_despesas_por_funcao},
    "consultar_investimentos": {"func": consultar_investimentos},
    "calcular_resultado_primario": {"func": calcular_resultado_primario},
    "gerar_resumo_fiscal": {"func": gerar_resumo_fiscal},
    "gerar_relatorio_completo": {"func": gerar_relatorio_completo},
}

# --- Schema das Ferramentas para o LLM ---
TOOLS_SCHEMA = [
    # Ferramentas originais
    {"type": "function", "function": {
        "name": "consultar_rgf_bruto",
        "description": "Consulta dados brutos de pessoal do RGF para um ano e município.",
        "parameters": {"type": "object",
            "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}},
            "required": ["ano", "cod_ibge"]}}},
    {"type": "function", "function": {
        "name": "calcular_indicador_endividamento",
        "description": "Calcula DC/RCL e a nota CAPAG (Indicador I).",
        "parameters": {"type": "object",
            "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}},
            "required": ["ano", "cod_ibge"]}}},
    {"type": "function", "function": {
        "name": "calcular_limite_pessoal",
        "description": "Calcula DTP/RCL e verifica o limite LRF de 54%.",
        "parameters": {"type": "object",
            "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}},
            "required": ["ano", "cod_ibge"]}}},
    {"type": "function", "function": {
        "name": "comparar_indicador",
        "description": "Compara um indicador (endividamento ou pessoal) entre dois anos.",
        "parameters": {"type": "object",
            "properties": {
                "indicador": {"type": "string", "enum": ["endividamento", "pessoal"]},
                "ano1": {"type": "integer"}, "ano2": {"type": "integer"},
                "cod_ibge": {"type": "integer"}},
            "required": ["indicador", "ano1", "ano2", "cod_ibge"]}}},
    # Ferramentas de dívida (RGF Anexo 02)
    {"type": "function", "function": {
        "name": "consultar_precatorios",
        "description": ("Consulta o estoque de precatórios no RGF Anexo 02, "
                        "detalhado por categoria (anteriores/posteriores a 05/05/2000)."),
        "parameters": {"type": "object",
            "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}},
            "required": ["ano", "cod_ibge"]}}},
    {"type": "function", "function": {
        "name": "consultar_restos_a_pagar",
        "description": "Consulta o estoque de Restos a Pagar no RGF Anexo 02.",
        "parameters": {"type": "object",
            "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}},
            "required": ["ano", "cod_ibge"]}}},
    {"type": "function", "function": {
        "name": "consultar_divida_detalhada",
        "description": ("Consulta DC, DCL e deduções (disponibilidade de caixa, "
                        "haveres, RAP processados) no RGF Anexo 02."),
        "parameters": {"type": "object",
            "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}},
            "required": ["ano", "cod_ibge"]}}},
    # Ferramentas de escopo ampliado
    {"type": "function", "function": {
        "name": "consultar_balanco_patrimonial",
        "description": "Consulta Ativo, Passivo e PL no DCA (Anexo I-AB).",
        "parameters": {"type": "object",
            "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}},
            "required": ["ano", "cod_ibge"]}}},
    {"type": "function", "function": {
        "name": "consultar_receitas_despesas",
        "description": "Consulta receitas arrecadadas e despesas empenhadas (RREO Anexo 01).",
        "parameters": {"type": "object",
            "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}},
            "required": ["ano", "cod_ibge"]}}},
    {"type": "function", "function": {
        "name": "consultar_liquidez",
        "description": "Consulta o índice de liquidez corrente (DCA).",
        "parameters": {"type": "object",
            "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}},
            "required": ["ano", "cod_ibge"]}}},
    {"type": "function", "function": {
        "name": "consultar_composicao_receitas",
        "description": "Consulta a composição das receitas por categoria econômica (RREO Anexo 01).",
        "parameters": {"type": "object",
            "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}},
            "required": ["ano", "cod_ibge"]}}},
    {"type": "function", "function": {
        "name": "consultar_despesas_por_funcao",
        "description": "Consulta despesas empenhadas por função (RREO Anexo 02).",
        "parameters": {"type": "object",
            "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}},
            "required": ["ano", "cod_ibge"]}}},
    {"type": "function", "function": {
        "name": "consultar_investimentos",
        "description": "Consulta investimentos (grupo 4) no RREO Anexo 01.",
        "parameters": {"type": "object",
            "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}},
            "required": ["ano", "cod_ibge"]}}},
    {"type": "function", "function": {
        "name": "calcular_resultado_primario",
        "description": "Calcula o resultado primário acima da linha (RREO Anexo 01).",
        "parameters": {"type": "object",
            "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}},
            "required": ["ano", "cod_ibge"]}}},
    {"type": "function", "function": {
        "name": "gerar_resumo_fiscal",
        "description": "Gera uma tabela consolidada dos principais indicadores para um intervalo de anos.",
        "parameters": {"type": "object",
            "properties": {"ano_inicial": {"type": "integer"},
                           "ano_final": {"type": "integer"},
                           "cod_ibge": {"type": "integer"}},
            "required": ["ano_inicial", "ano_final", "cod_ibge"]}}},
    # Relatório Completo (nova)
    {"type": "function", "function": {
        "name": "gerar_relatorio_completo",
        "description": ("Gera um relatório completo com os 14 indicadores fiscais "
                        "(balanço, receitas/despesas, DC, DCL, precatórios, RAP, "
                        "DTP/RCL, liquidez, composição, funções, investimentos, "
                        "endividamento, resultado primário) para um intervalo de anos."),
        "parameters": {"type": "object",
            "properties": {"ano_inicial": {"type": "integer"},
                           "ano_final": {"type": "integer"},
                           "cod_ibge": {"type": "integer"}},
            "required": ["ano_inicial", "ano_final", "cod_ibge"]}}}
]

# --- Orquestrador (Chamada ao LLM) ---
def chamar_llm(mensagens: list) -> dict:
    client = Groq(api_key=API_KEY)

    memoria = carregar_memoria()
    municipio_contexto = (
        f"O último município consultado tem o código IBGE {memoria['ultimo_municipio']}."
        if 'ultimo_municipio' in memoria else "Nenhum município definido ainda."
    )

    system_prompt = {
    "role": "system",
    "content": f"""Você é um analista fiscal especialista no SICONFI.
Use as ferramentas fornecidas para obter dados. NUNCA invente valores.

CONTEXTO ATUAL: {municipio_contexto}
Último ano fiscal fechado: {ultimo_ano_fechado()}.

ESCOPO DAS FERRAMENTAS (não tente usar fora disso):
- consultar_rgf_bruto: contas de pessoal do RGF.
- calcular_indicador_endividamento: DC/RCL e nota CAPAG.
- calcular_limite_pessoal: DTP/RCL e limite LRF.
- comparar_indicador: comparação de endividamento ou pessoal entre anos.
- consultar_precatorios: precatórios do RGF Anexo 02.
- consultar_restos_a_pagar: Restos a Pagar do RGF Anexo 02.
- consultar_divida_detalhada: DC, DCL e deduções do RGF Anexo 02.
- consultar_balanco_patrimonial: Ativo, Passivo e PL do DCA.
- consultar_receitas_despesas: receitas arrecadadas e despesas empenhadas (RREO Anexo 01).
- consultar_liquidez: liquidez corrente (DCA).
- consultar_composicao_receitas: composição das receitas (RREO Anexo 01).
- consultar_despesas_por_funcao: despesas por função (RREO Anexo 02).
- consultar_investimentos: investimentos (grupo 4, RREO Anexo 01).
- calcular_resultado_primario: resultado primário acima da linha.
- gerar_resumo_fiscal: tabela consolidada de indicadores para um intervalo de anos.
- gerar_relatorio_completo: relatório completo com os 14 indicadores fiscais.

REGRAS DE OURO:
1. NUNCA faça cálculos matemáticos por conta própria — use as ferramentas.
2. Para precatórios, use 'consultar_precatorios' (NÃO use 'consultar_rgf_bruto').
3. Para Restos a Pagar, use 'consultar_restos_a_pagar'.
4. Para dívida detalhada, use 'consultar_divida_detalhada'.
5. Para dívida/CAPAG, use 'calcular_indicador_endividamento'.
   - Limites CAPAG: A <60%, B 60%–100%, C >100% (Portaria MF 1.583/2023).
6. Para despesa com pessoal/LRF, use 'calcular_limite_pessoal'.
   - Limite LRF: 54% da RCL para o Executivo municipal (art. 20, III, 'b').
7. Para comparar anos, use 'comparar_indicador'.
8. Para balanço, liquidez, receitas/despesas, composição, funções,
   investimentos, resultado primário ou resumo, use a ferramenta específica.
9. Se o usuário não informar o código IBGE, use o do contexto acima.
10. Se o ano solicitado for maior que {ultimo_ano_fechado()}, informe que
    o ano ainda não está fiscalmente fechado e sugira o último disponível.
11. Se o tema NÃO estiver no escopo, responda: "Não tenho ferramenta para
    consultar [tema]. Posso responder sobre pessoal, endividamento, precatórios,
    restos a pagar, dívida detalhada, balanço, liquidez, receitas/despesas,
    composição de receitas, despesas por função, investimentos, resultado
    primário ou resumo fiscal."
12. NÃO repita a mesma ferramenta com os mesmos argumentos. Se a resposta
    anterior não foi suficiente, peça ao usuário para refinar a pergunta.
15. Para pedidos de "relatório completo", "todos os indicadores" ou
    "análise geral", use 'gerar_relatorio_completo' (NÃO chame as
    ferramentas individuais uma a uma — isso estouraria o limite de passos).
    Após receber o relatório, interprete os resultados: destaque pontos
    fortes, riscos e recomendações, citando a fonte (RGF, RREO, DCA).

    Na interpretação, estruture a resposta em:
    1. Pontos fortes (com valores e fontes)
    2. Riscos (com valores e fontes)
    3. Recomendações (com base no Manual 2026)

Se você já tem a resposta final, responda em texto simples e cite a fonte
(RGF Anexo 02, Anexo 06, RREO Anexo 01/02, DCA)."""
}

    mensagens_completas = [system_prompt] + mensagens

    try:
        response = client.chat.completions.create(
            model="openai/gpt-oss-120b",
            messages=mensagens_completas,
            tools=TOOLS_SCHEMA,
            tool_choice="auto",
            max_tokens=4096,
            temperature=0.1
        )
        message = response.choices[0].message
        if message.tool_calls:
            tc = message.tool_calls[0]
            return {"tool": tc.function.name, "args": json.loads(tc.function.arguments),
                    "tool_call_id": tc.id}
        return {"answer": message.content}
    except Exception as e:
        logging.error(f"Erro na chamada do Groq: {e}")
        return {"answer": f"Erro no modelo: {e}"}

def executar_ferramenta(nome: str, args: dict) -> str:
    if nome not in TOOLS:
        return f"Erro: Ferramenta '{nome}' não permitida."
    try:
        return TOOLS[nome]["func"](**args)
    except Exception as e:
        logging.error(f"Erro ao executar {nome}: {e}")
        return f"Erro ao executar: {e}"

# --- Loop Principal do Agente (com detecção de loop tolerante) ---
def agente(objetivo: str, historico_anterior: list = None, max_passos: int = 20):
    historico = (historico_anterior or []) + [{"role": "user", "content": objetivo}]
    contagem_chamadas = {}
    LIMITE_REPETICAO = 2

    for passo in range(max_passos):
        resposta_llm = chamar_llm(historico)

        if "answer" in resposta_llm:
            return resposta_llm["answer"]

        if "tool" in resposta_llm:
            chave = (resposta_llm["tool"],
                     json.dumps(resposta_llm["args"], sort_keys=True))
            contagem_chamadas[chave] = contagem_chamadas.get(chave, 0) + 1

            if contagem_chamadas[chave] > LIMITE_REPETICAO:
                return (
                    f"⚠️ Detectei que a ferramenta '{resposta_llm['tool']}' foi "
                    f"chamada repetidamente com os mesmos argumentos "
                    f"({resposta_llm['args']}). Isso pode indicar que:\n"
                    f"1. O dado que você quer não está disponível para esse ano/ente.\n"
                    f"2. A consulta precisa ser mais específica "
                    f"(ex.: 'mostre apenas a DTP').\n\n"
                    f"Tente reformular a pergunta ou verificar se o ano está correto."
                )

            resultado = executar_ferramenta(resposta_llm["tool"], resposta_llm["args"])
            historico.append({
                "role": "assistant", "content": None,
                "tool_calls": [{"id": resposta_llm["tool_call_id"], "type": "function",
                    "function": {"name": resposta_llm["tool"],
                                 "arguments": json.dumps(resposta_llm["args"])}}]
            })
            historico.append({"role": "tool",
                              "tool_call_id": resposta_llm["tool_call_id"],
                              "content": resultado})
        else:
            return "Erro: Resposta inválida do modelo."
    return "Limite de passos atingido."

# --- Interface do Usuário (Streamlit) ---
# --- Interface do Usuário (Streamlit) ---
st.title("🤖 Agente Fiscal SICONFI")

# BARRA LATERAL
with st.sidebar:
    st.header("📍 Seleção de Município")
    estados = get_estados()
    if estados:
        uf_sigla = st.selectbox("Estado (UF):", options=list(estados.keys()),
                                index=None, placeholder="Escolha um Estado...")
        if uf_sigla:
            uf_id = estados[uf_sigla]
            municipios = get_municipios(uf_id)
            if municipios:
                municipio_nome = st.selectbox(
                    f"Município ({uf_sigla}):",
                    options=list(municipios.keys()), index=None,
                    placeholder="Escolha um Município...")
                if municipio_nome:
                    cod_ibge = municipios[municipio_nome]
                    st.success(f"**{municipio_nome}**\nCódigo IBGE: {cod_ibge}")
                    st.caption(f"Último ano fiscal fechado: **{ultimo_ano_fechado()}**")

                    memoria = carregar_memoria()
                    if memoria.get('ultimo_municipio') != cod_ibge:
                        memoria['ultimo_municipio'] = cod_ibge
                        memoria['ultimo_nome'] = municipio_nome
                        salvar_memoria(memoria)
                        st.session_state.messages = []
                        st.rerun()

    if st.button("🗑️ Limpar conversa"):
        st.session_state.messages = []
        st.rerun()

    # --- Disclaimer na Barra Lateral ---
    st.markdown("---")
    st.markdown(
        """
        <div style="margin-top: 16px; font-size: 11px; color: #d39e00; font-weight: 500; margin-bottom: 4px;">
            ⚠️ <strong>Aviso Legal:</strong>
        </div>
        <div style="font-size: 11px; color: #6c757d; line-height: 1.4;">
            Ferramenta de análise exploratória com fins educacionais e de pesquisa.
            Não substitui auditoria contábil oficial, parecer técnico ou a consulta aos relatórios fiscais originais do ente.
        </div>
        """,
        unsafe_allow_html=True
    )


# Criar as abas
tab_chat, tab_guia = st.tabs(["💬 Chat", "📖 Guia de Uso"])

# ==========================================
# ABA 1: GUIA DE USO (ORIENTAÇÃO)
# ==========================================
with tab_guia:
    st.header("Bem-vindo ao Agente Fiscal SICONFI")
    st.markdown("""
    Este agente foi projetado para facilitar a análise fiscal de municípios brasileiros, 
    extraindo dados diretamente do **Siconfi** (Sistema de Informações Contábeis e Fiscais do Setor Público Brasileiro).
    
    ### 🎯 O que ele pode fazer?
    O agente é capaz de calcular e interpretar indicadores baseados no **Manual de Análise Fiscal 2026** (Tesouro Nacional), tais como:
    - **Endividamento (CAPAG):** Dívida Consolidada / RCL.
    - **Limite de Pessoal (LRF):** Despesa Total com Pessoal / RCL (limite de 54%).
    - **Precatórios e Restos a Pagar:** Estoques e evolução.
    - **Balanço Patrimonial e Liquidez:** Ativo, Passivo e Índice de Liquidez Corrente.
    - **Receitas e Despesas:** Composição, Resultado Primário e Investimentos.
    
    ### 💡 Como fazer perguntas (Exemplos)
    Para obter as melhores respostas, seja específico. Sempre que possível, inclua o **ano** e o **indicador** desejado.
    
    **Exemplos de perguntas individuais:**
    - *"Qual foi o índice de liquidez corrente em 2024?"*
    - *"A despesa com pessoal em 2023 ficou dentro do limite de 54%?"*
    - *"Mostre o estoque de precatórios de 2022."*
    - *"Qual o resultado primário de 2024?"*
    
    **Exemplos de perguntas combinadas:**
    - *"Compare a despesa com pessoal entre 2021 e 2024."*
    - *"Faça um diagnóstico rápido do município em 2024: como está o endividamento, o limite de pessoal e a liquidez?"*
    
    **Pedido de Relatório Completo:**
    - *"Faça um relatório completo da situação fiscal do município, de 2019 a 2025. Extraia os 14 indicadores e interprete os resultados, destacando pontos fortes, riscos e recomendações."*
    
    ### ⚠️ Limitações Importantes
    - O agente **só responde** sobre os temas para os quais possui ferramentas (ex.: não responde sobre IDEB, merenda escolar ou dados populacionais).
    - O último ano fiscal fechado é **{ultimo_ano_fechado()}**. O agente não analisará anos posteriores, pois os dados ainda não foram consolidados no Siconfi.
    - Esta é uma ferramenta de **apoio à decisão**. Não substitui laudos técnicos, auditorias ou a consulta aos relatórios originais.
    
    ### 🚀 Como começar?
    1. Selecione o **Estado (UF)** e o **Município** na barra lateral esquerda.
    2. Vá para a aba **"💬 Chat"** e digite sua pergunta.
    """)

# ==========================================
# ABA 2: CHAT (AGENTE)
# ==========================================
with tab_chat:
    st.markdown("Selecione o município na barra lateral e faça sua pergunta no chat.")
    
    # --- Chat ---
    if "messages" not in st.session_state:
        st.session_state.messages = []

    for message in st.session_state.messages:
        with st.chat_message(message["role"]):
            st.markdown(message["content"])

    if prompt := st.chat_input("Qual sua pergunta sobre o município?"):
        memoria = carregar_memoria()
        if 'ultimo_municipio' not in memoria:
            st.warning("⚠️ Por favor, selecione um município na barra lateral antes de fazer uma pergunta.")
        else:
            st.session_state.messages.append({"role": "user", "content": prompt})
            with st.chat_message("user"):
                st.markdown(prompt)

            with st.chat_message("assistant"):
                with st.spinner("Analisando os dados do SICONFI..."):
                    historico_anterior = (
                        st.session_state.messages[-4:-1]
                        if len(st.session_state.messages) > 1 else []
                    )
                    resposta = agente(prompt, historico_anterior=historico_anterior)
                st.markdown(resposta)

            st.session_state.messages.append({"role": "assistant", "content": resposta})
            
# --- Rodapé com Disclaimer ---
st.markdown("""
<style>
.footer {
    position: fixed;
    left: 0;
    bottom: 0;
    width: 100%;
    background-color: rgba(255, 255, 255, 0.95); /* Fundo leve para garantir legibilidade sobre o conteúdo */
    color: #6c757d;
    text-align: center;
    padding: 8px 10px;
    font-size: 13px;
    z-index: 100;
    border-top: 1px solid #e9ecef;
    line-height: 1.4;
}
/* Ajuste para modo escuro do Streamlit */
[data-theme="dark"] .footer {
    background-color: rgba(14, 17, 23, 0.95);
    border-top: 1px solid #262730;
}
.footer a {
    color: #007bff;
    text-decoration: none;
    font-weight: bold;
}
.footer a:hover {
    text-decoration: underline;
}
</style>
<div class="footer">
    <span>
        Desenvolvido por <a href="https://ferreiraguilher.me" target="_blank">Guilherme Ferreira</a> |
        <a href="https://github.com/guiajf" target="_blank">GitHub</a>
    </span>
</div>
""", unsafe_allow_html=True)
