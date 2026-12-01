import streamlit as st
import json
import logging
import os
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
    """Busca a lista de Estados na API do IBGE."""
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
    """Busca a lista de municípios de um Estado na API do IBGE."""
    try:
        res = requests.get(f"https://servicodados.ibge.gov.br/api/v1/localidades/estados/{uf_id}/municipios", timeout=10)
        res.raise_for_status()
        municipios = sorted(res.json(), key=lambda x: x['nome'])
        return {m['nome']: m['id'] for m in municipios}
    except Exception as e:
        st.error(f"Erro ao buscar municípios: {e}")
        return {}

# --- Funções Auxiliares do SICONFI ---
def obter_dados_siconfi(ano: int, cod_ibge: int):
    try:
        from siconfipy import get_fiscal
        return get_fiscal(year=[ano], period=[3], cod=cod_ibge)
    except Exception as e:
        logging.error(f"Erro ao extrair dados do SICONFI: {e}")
        return None

def extrair_valor_divida_rcl(rgf):
    if rgf is None: return None, None
    divida = rgf[
        (rgf['anexo'].str.contains('Anexo 02', na=False, case=False)) &
        (rgf['conta'].str.contains('DÍVIDA CONSOLIDADA', case=False, na=False)) &
        (~rgf['conta'].str.contains('LÍQUIDA', case=False, na=False))
    ]
    rcl = rgf[
        (rgf['anexo'].str.contains('Anexo 0[26]', regex=True, na=False, case=False)) &
        (rgf['conta'].str.contains('RECEITA CORRENTE LÍQUIDA - RCL', case=False, na=False))
    ]
    return (divida['valor'].max() if not divida.empty else None, 
            rcl['valor'].max() if not rcl.empty else None)

def classificar_capag(percentual):
    if percentual < 60: return "A (Excelente)"
    elif percentual <= 100: return "B (Atenção)"
    else: return "C (Crítico)"

# --- Funções das Ferramentas (Tools) ---

def consultar_rgf_bruto(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: consultar_rgf_bruto(ano={ano}, cod_ibge={cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)
    
    rgf = obter_dados_siconfi(ano, cod_ibge)
    if rgf is None: return "Erro ao acessar o SICONFI."
    
    dados = rgf[rgf['conta'].str.contains('PESSOAL', case=False, na=False)]
    if 'coluna' in dados.columns:
        totais = dados[dados['coluna'].str.contains('ÚLTIMOS 12 MESES', case=False, na=False)]
        if not totais.empty: dados = totais

    if dados.empty: return f"Não foram encontrados dados de pessoal para {cod_ibge} em {ano}."
    
    dados_limpos = dados.drop_duplicates(subset=['conta'], keep='first')
    resumo = dados_limpos[['conta', 'valor']].head(10).to_string()
    return f"Dados de pessoal do RGF para {cod_ibge} em {ano}:\n{resumo}"

def calcular_indicador_endividamento(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: calcular_indicador_endividamento(ano={ano}, cod_ibge={cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)
    
    rgf = obter_dados_siconfi(ano, cod_ibge)
    if rgf is None: return "Erro ao acessar o SICONFI."
    
    v_divida, v_rcl = extrair_valor_divida_rcl(rgf)
    if v_divida is None or v_rcl is None: return f"Dados não encontrados para {cod_ibge} em {ano}."
    if v_rcl == 0: return "RCL igual a zero."
        
    percentual = (v_divida / v_rcl) * 100
    nota = classificar_capag(percentual)
    return (f"Indicador de Endividamento (CAPAG) para {cod_ibge} em {ano}:\n"
            f"- Dívida: R$ {v_divida:,.2f}\n- RCL: R$ {v_rcl:,.2f}\n"
            f"- Percentual: {percentual:.2f}%\n- Classificação: {nota}")

def calcular_limite_pessoal(ano: int, cod_ibge: int) -> str:
    logging.info(f"Tool: calcular_limite_pessoal(ano={ano}, cod_ibge={cod_ibge})")
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)
    
    rgf = obter_dados_siconfi(ano, cod_ibge)
    if rgf is None: return "Erro ao acessar o SICONFI."
    
    dtp = rgf[(rgf['anexo'].str.contains('Anexo 06', na=False)) & 
              (rgf['coluna'].str.contains('VALOR', na=False)) & 
              (rgf['conta'].str.fullmatch('Despesa Total com Pessoal - DTP', case=True, na=False))]
    rcl = rgf[(rgf['anexo'].str.contains('Anexo 06', na=False)) & 
              (rgf['conta'].str.fullmatch('Receita Corrente Líquida', case=True, na=False))]
    
    if dtp.empty or rcl.empty: return f"Dados não encontrados para {cod_ibge} em {ano}."
        
    v_dtp, v_rcl = dtp['valor'].sum(), rcl['valor'].sum()
    if v_rcl == 0: return "RCL igual a zero."
        
    percentual = (v_dtp / v_rcl) * 100
    status = "ACIMA do limite" if percentual > 54 else "DENTRO do limite"
    return (f"Despesa com Pessoal para {cod_ibge} em {ano}:\n"
            f"- DTP: R$ {v_dtp:,.2f}\n- RCL: R$ {v_rcl:,.2f}\n"
            f"- Percentual: {percentual:.2f}%\n- Status: {status} (Limite: 54%)")

def comparar_indicador(indicador: str, ano1: int, ano2: int, cod_ibge: int) -> str:
    logging.info(f"Tool: comparar_indicador({indicador}, {ano1}, {ano2}, {cod_ibge})")
    resultados = {}
    for ano in [ano1, ano2]:
        rgf = obter_dados_siconfi(ano, cod_ibge)
        if rgf is None: return f"Erro ao acessar SICONFI para {ano}."
        
        if indicador == "endividamento":
            v_d, v_r = extrair_valor_divida_rcl(rgf)
            resultados[ano] = (v_d / v_r * 100) if v_d and v_r and v_r != 0 else None
        elif indicador == "pessoal":
            dtp = rgf[(rgf['anexo'].str.contains('Anexo 06', na=False)) & 
                      (rgf['coluna'].str.contains('VALOR', na=False)) & 
                      (rgf['conta'].str.fullmatch('Despesa Total com Pessoal - DTP', case=True, na=False))]
            rcl = rgf[(rgf['anexo'].str.contains('Anexo 06', na=False)) & 
                      (rgf['conta'].str.fullmatch('Receita Corrente Líquida', case=True, na=False))]
            resultados[ano] = (dtp['valor'].sum() / rcl['valor'].sum() * 100) if not dtp.empty and not rcl.empty and rcl['valor'].sum() != 0 else None
        else:
            return "Indicador inválido. Use 'endividamento' ou 'pessoal'."

    resposta = f"Comparação de '{indicador}' para {cod_ibge}:\n"
    resposta += f"- {ano1}: {resultados[ano1]:.2f}%\n" if resultados[ano1] is not None else f"- {ano1}: Indisponível\n"
    resposta += f"- {ano2}: {resultados[ano2]:.2f}%\n" if resultados[ano2] is not None else f"- {ano2}: Indisponível\n"

    if resultados[ano1] is not None and resultados[ano2] is not None:
        variacao = resultados[ano2] - resultados[ano1]
        direcao = "aumentou" if variacao > 0 else "diminuiu"
        resposta += f"\nVariação: {variacao:+.2f} p.p. (o indicador {direcao})."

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
    {"type": "function", "function": {"name": "consultar_rgf_bruto", "description": "Consulta dados brutos do RGF.", "parameters": {"type": "object", "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}}, "required": ["ano", "cod_ibge"]}}},
    {"type": "function", "function": {"name": "calcular_indicador_endividamento", "description": "Calcula a Dívida / RCL e a nota CAPAG.", "parameters": {"type": "object", "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}}, "required": ["ano", "cod_ibge"]}}},
    {"type": "function", "function": {"name": "calcular_limite_pessoal", "description": "Calcula a DTP / RCL e verifica o limite de 54%.", "parameters": {"type": "object", "properties": {"ano": {"type": "integer"}, "cod_ibge": {"type": "integer"}}, "required": ["ano", "cod_ibge"]}}},
    {"type": "function", "function": {"name": "comparar_indicador", "description": "Compara um indicador entre dois anos.", "parameters": {"type": "object", "properties": {"indicador": {"type": "string", "enum": ["endividamento", "pessoal"]}, "ano1": {"type": "integer"}, "ano2": {"type": "integer"}, "cod_ibge": {"type": "integer"}}, "required": ["indicador", "ano1", "ano2", "cod_ibge"]}}}
]

# --- Orquestrador (Chamada ao LLM) ---
def chamar_llm(mensagens: list) -> dict:
    client = Groq(api_key=API_KEY)
    
    # Recupera a memória para o contexto
    memoria = carregar_memoria()
    municipio_contexto = f"O último município consultado tem o código IBGE {memoria['ultimo_municipio']}." if 'ultimo_municipio' in memoria else "Nenhum município definido ainda."

    system_prompt = {
        "role": "system",
        "content": f"""Você é um analista fiscal especialista no SICONFI. 
        Use as ferramentas fornecidas para obter dados.
        
        CONTEXTO ATUAL: {municipio_contexto}
        
        REGRAS DE OURO:
        1. NUNCA tente fazer cálculos matemáticos por conta própria.
        2. Para dívida/CAPAG, use 'calcular_indicador_endividamento'.
        3. Para despesa com pessoal/LRF, use 'calcular_limite_pessoal'.
        4. Para comparar anos, use 'comparar_indicador'.
        5. Para ver tabelas, use 'consultar_rgf_bruto'.
        6. Se o usuário não informar o código IBGE, use o código do contexto acima.
        
        Se você já tem a resposta final, responda em texto simples."""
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
            return {"tool": tc.function.name, "args": json.loads(tc.function.arguments), "tool_call_id": tc.id}
        return {"answer": message.content}
    except Exception as e:
        logging.error(f"Erro na chamada do Groq: {e}")
        return {"answer": f"Erro no modelo: {e}"}

def executar_ferramenta(nome: str, args: dict) -> str:
    if nome not in TOOLS: return f"Erro: Ferramenta '{nome}' não permitida."
    try: return TOOLS[nome]["func"](**args)
    except Exception as e: return f"Erro ao executar: {e}"

# --- Loop Principal do Agente ---
def agente(objetivo: str, max_passos: int = 5):
    historico = [{"role": "user", "content": objetivo}]
    for _ in range(max_passos):
        resposta_llm = chamar_llm(historico)
        if "answer" in resposta_llm:
            return resposta_llm["answer"]
        if "tool" in resposta_llm:
            resultado = executar_ferramenta(resposta_llm["tool"], resposta_llm["args"])
            historico.append({"role": "assistant", "content": None, "tool_calls": [{"id": resposta_llm["tool_call_id"], "type": "function", "function": {"name": resposta_llm["tool"], "arguments": json.dumps(resposta_llm["args"])}}]})
            historico.append({"role": "tool", "tool_call_id": resposta_llm["tool_call_id"], "content": resultado})
        else:
            return "Erro: Resposta inválida do modelo."
    return "Limite de passos atingido."

# --- Interface do Usuário (Streamlit) ---
st.title("🤖 Agente Fiscal SICONFI")
st.markdown("Selecione o município na barra lateral e faça sua pergunta no chat.")

# BARRA LATERAL: Seleção de Estado e Município
with st.sidebar:
    st.header("📍 Seleção de Município")
    estados = get_estados()
    if estados:
        uf_sigla = st.selectbox("Estado (UF):", options=list(estados.keys()), index=None, placeholder="Escolha um Estado...")
        if uf_sigla:
            uf_id = estados[uf_sigla]
            municipios = get_municipios(uf_id)
            if municipios:
                municipio_nome = st.selectbox(f"Município ({uf_sigla}):", options=list(municipios.keys()), index=None, placeholder="Escolha um Município...")
                if municipio_nome:
                    cod_ibge = municipios[municipio_nome]
                    st.success(f"**{municipio_nome}**\nCódigo IBGE: {cod_ibge}")
                    
                    # Salva o município na memória assim que ele é selecionado
                    memoria = carregar_memoria()
                    if memoria.get('ultimo_municipio') != cod_ibge:
                        memoria['ultimo_municipio'] = cod_ibge
                        memoria['ultimo_nome'] = municipio_nome
                        salvar_memoria(memoria)
                        st.rerun() # Recarrega para atualizar o contexto do agente

# --- Chat ---
if "messages" not in st.session_state:
    st.session_state.messages = []

for message in st.session_state.messages:
    with st.chat_message(message["role"]):
        st.markdown(message["content"])

if prompt := st.chat_input("Qual sua pergunta sobre o município?"):
    # Verifica se um município foi selecionado
    memoria = carregar_memoria()
    if 'ultimo_municipio' not in memoria:
        st.warning("⚠️ Por favor, selecione um município na barra lateral antes de fazer uma pergunta.")
    else:
        st.session_state.messages.append({"role": "user", "content": prompt})
        with st.chat_message("user"):
            st.markdown(prompt)

        with st.chat_message("assistant"):
            with st.spinner("Analisando os dados do SICONFI..."):
                resposta = agente(prompt)
            st.markdown(resposta)
        
        st.session_state.messages.append({"role": "assistant", "content": resposta})

# --- Rodapé ---
st.markdown("""
<style>
.footer {
    position: fixed;
    left: 0;
    bottom: 0;
    width: 100%;
    background-color: transparent;
    color: #6c757d;
    text-align: center;
    padding: 10px;
    font-size: 14px;
    z-index: 100;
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
    Desenvolvido por <a href="https://ferreiraguilher.me" target="_blank">Guilherme Ferreira</a> | 
    <a href="https://github.com/guiajf" target="_blank">GitHub</a>
</div>
""", unsafe_allow_html=True)
