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

# --- Funções das Ferramentas (Tools) ---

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

# --- Registro das Ferramentas ---
TOOLS = {
    "consultar_rgf_bruto": {"func": consultar_rgf_bruto},
    "calcular_indicador_endividamento": {"func": calcular_indicador_endividamento},
    "calcular_limite_pessoal": {"func": calcular_limite_pessoal},
    "comparar_indicador": {"func": comparar_indicador}
}

# --- Schema das Ferramentas para o LLM ---
TOOLS_SCHEMA = [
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
            "required": ["indicador", "ano1", "ano2", "cod_ibge"]}}}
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

REGRAS DE OURO:
1. NUNCA faça cálculos matemáticos por conta própria — use as ferramentas.
2. Para dívida/CAPAG, use 'calcular_indicador_endividamento'.
   - Limites CAPAG: A <60%, B 60%–100%, C >100% (Portaria MF 1.583/2023).
3. Para despesa com pessoal/LRF, use 'calcular_limite_pessoal'.
   - Limite LRF: 54% da RCL para o Executivo municipal (art. 20, III, 'b').
4. Para comparar anos, use 'comparar_indicador'.
5. Para ver tabelas brutas, use 'consultar_rgf_bruto'.
6. Se o usuário não informar o código IBGE, use o do contexto acima.
7. Se o ano solicitado for maior que {ultimo_ano_fechado()}, informe que
   o ano ainda não está fiscalmente fechado e sugira o último disponível.
8. NÃO repita a mesma ferramenta com os mesmos argumentos. Se a resposta
   anterior não foi suficiente, peça ao usuário para refinar a pergunta.

Se você já tem a resposta final, responda em texto simples e cite a fonte
(RGF Anexo 02, Anexo 06, etc.)."""
    }

    mensagens_completas = [system_prompt] + mensagens

    try:
        response = client.chat.completions.create(
            model="openai/gpt-oss-120b",
            messages=mensagens_completas,
            tools=TOOLS_SCHEMA,
            tool_choice="auto",
            max_tokens=1024,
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
def agente(objetivo: str, historico_anterior: list = None, max_passos: int = 6):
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
st.title("🤖 Agente Fiscal SICONFI")
st.markdown("Selecione o município na barra lateral e faça sua pergunta no chat.")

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
                # Inclui as últimas 4 mensagens do histórico para contexto
                historico_anterior = (
                    st.session_state.messages[-4:-1]
                    if len(st.session_state.messages) > 1 else []
                )
                resposta = agente(prompt, historico_anterior=historico_anterior)
            st.markdown(resposta)

        st.session_state.messages.append({"role": "assistant", "content": resposta})

# --- Rodapé ---
st.markdown("""
<style>
.footer { position: fixed; left: 0; bottom: 0; width: 100%;
          background-color: transparent; color: #6c757d; text-align: center;
          padding: 10px; font-size: 14px; z-index: 100; }
.footer a { color: #007bff; text-decoration: none; font-weight: bold; }
.footer a:hover { text-decoration: underline; }
</style>
<div class="footer">
    Desenvolvido por <a href="https://ferreiraguilher.me" target="_blank">Guilherme Ferreira</a> |
    <a href="https://github.com/guiajf" target="_blank">GitHub</a>
</div>
""", unsafe_allow_html=True)
