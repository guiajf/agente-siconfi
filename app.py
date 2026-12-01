import streamlit as st
import json
import logging
import os
import pandas as pd
from pathlib import Path
from groq import Groq

# --- Configurações Iniciais ---
st.set_page_config(page_title="Agente Fiscal SICONFI", page_icon="🤖", layout="wide")

# Configuração de Logs
logging.basicConfig(
    filename="agent.log",
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

# Recupera a chave da API dos Secrets do Streamlit
try:
    API_KEY = st.secrets["GROQ_SICONFI_API_KEY"]
except Exception:
    API_KEY = os.environ.get("GROQ_SICONFI_API_KEY", "")

# --- Memória (Longo Prazo) ---
MEMORY_FILE = Path("memory.json")

def carregar_memoria():
    if MEMORY_FILE.exists():
        try:
            return json.loads(MEMORY_FILE.read_text())
        except:
            return {}
    return {}

def salvar_memoria(memoria):
    MEMORY_FILE.write_text(json.dumps(memoria, indent=2))

# --- Funções Auxiliares ---

def obter_dados_siconfi(ano: int, cod_ibge: int):
    """Função base para extrair dados do SICONFI, com tratamento de erro."""
    try:
        from siconfipy import get_fiscal
        return get_fiscal(year=[ano], period=[3], cod=cod_ibge)
    except Exception as e:
        logging.error(f"Erro ao extrair dados do SICONFI: {e}")
        return None

def extrair_valor_divida_rcl(rgf):
    """Extrai Dívida Consolidada e RCL de um DataFrame do RGF."""
    if rgf is None:
        return None, None
    
    divida = rgf[
        (rgf['anexo'].str.contains('Anexo 02', na=False, case=False)) &
        (rgf['conta'].str.contains('DÍVIDA CONSOLIDADA', case=False, na=False)) &
        (~rgf['conta'].str.contains('LÍQUIDA', case=False, na=False))
    ]
    rcl = rgf[
        (rgf['anexo'].str.contains('Anexo 0[26]', regex=True, na=False, case=False)) &
        (rgf['conta'].str.contains('RECEITA CORRENTE LÍQUIDA - RCL', case=False, na=False))
    ]
    
    valor_divida = divida['valor'].max() if not divida.empty else None
    valor_rcl = rcl['valor'].max() if not rcl.empty else None
    return valor_divida, valor_rcl

def classificar_capag(percentual):
    if percentual < 60:
        return "A (Excelente)"
    elif percentual <= 100:
        return "B (Atenção)"
    else:
        return "C (Crítico)"

# --- Funções das Ferramentas (Tools) ---

def consultar_rgf_bruto(ano: int, cod_ibge: int) -> str:
    """Busca dados brutos do RGF, priorizando a linha de totalização."""
    logging.info(f"Tool: consultar_rgf_bruto(ano={ano}, cod_ibge={cod_ibge})")
    
    # Salva o município na memória
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)
    
    rgf = obter_dados_siconfi(ano, cod_ibge)
    if rgf is None:
        return "Erro ao acessar o SICONFI."
    
    # Filtra a conta de pessoal
    dados = rgf[rgf['conta'].str.contains('PESSOAL', case=False, na=False)]
    
    # MELHORIA 1: Prioriza a linha de totalização
    if 'coluna' in dados.columns:
        totais = dados[dados['coluna'].str.contains('ÚLTIMOS 12 MESES', case=False, na=False)]
        if not totais.empty:
            dados = totais

    if dados.empty:
        return f"Não foram encontrados dados de pessoal para {cod_ibge} em {ano}."

    # Remove duplicatas de contas idênticas para uma visão mais limpa
    dados_limpos = dados.drop_duplicates(subset=['conta'], keep='first')
    resumo = dados_limpos[['conta', 'valor']].head(10).to_string()
    
    return f"Dados de pessoal do RGF para {cod_ibge} em {ano}:\n{resumo}"

def calcular_indicador_endividamento(ano: int, cod_ibge: int) -> str:
    """Calcula a Dívida Consolidada / RCL e a nota CAPAG."""
    logging.info(f"Tool: calcular_indicador_endividamento(ano={ano}, cod_ibge={cod_ibge})")
    
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)
    
    rgf = obter_dados_siconfi(ano, cod_ibge)
    if rgf is None:
        return "Erro ao acessar o SICONFI."
    
    valor_divida, valor_rcl = extrair_valor_divida_rcl(rgf)
    
    if valor_divida is None or valor_rcl is None:
        return f"Dados de Dívida ou RCL não encontrados para {cod_ibge} em {ano}."
    
    if valor_rcl == 0:
        return "RCL igual a zero. Não é possível calcular o indicador."
        
    percentual = (valor_divida / valor_rcl) * 100
    nota = classificar_capag(percentual)
        
    return (f"Indicador de Endividamento (CAPAG) para {cod_ibge} em {ano}:\n"
            f"- Dívida Consolidada: R$ {valor_divida:,.2f}\n"
            f"- RCL: R$ {valor_rcl:,.2f}\n"
            f"- Percentual: {percentual:.2f}%\n"
            f"- Classificação: {nota}")

def calcular_limite_pessoal(ano: int, cod_ibge: int) -> str:
    """Calcula o percentual da DTP sobre a RCL e verifica o limite da LRF."""
    logging.info(f"Tool: calcular_limite_pessoal(ano={ano}, cod_ibge={cod_ibge})")
    
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)
    
    rgf = obter_dados_siconfi(ano, cod_ibge)
    if rgf is None:
        return "Erro ao acessar o SICONFI."
    
    dtp = rgf[
        (rgf['anexo'].str.contains('Anexo 06', na=False)) &
        (rgf['coluna'].str.contains('VALOR', na=False)) &
        (rgf['conta'].str.fullmatch('Despesa Total com Pessoal - DTP', case=True, na=False))
    ]
    rcl = rgf[
        (rgf['anexo'].str.contains('Anexo 06', na=False)) &
        (rgf['conta'].str.fullmatch('Receita Corrente Líquida', case=True, na=False))
    ]
    
    if dtp.empty or rcl.empty:
        return f"Dados de Despesa com Pessoal ou RCL não encontrados para {cod_ibge} em {ano}."
        
    valor_dtp = dtp['valor'].sum()
    valor_rcl = rcl['valor'].sum()
    
    if valor_rcl == 0:
        return "RCL igual a zero. Não é possível calcular o indicador."
        
    percentual = (valor_dtp / valor_rcl) * 100
    status = "ACIMA do limite (Alerta Vermelho)" if percentual > 54 else "DENTRO do limite"
    
    return (f"Despesa com Pessoal para {cod_ibge} em {ano}:\n"
            f"- DTP: R$ {valor_dtp:,.2f}\n"
            f"- RCL: R$ {valor_rcl:,.2f}\n"
            f"- Percentual: {percentual:.2f}%\n"
            f"- Status: {status} (Limite LRF: 54%)")

# MELHORIA 2: Nova ferramenta de comparação
def comparar_indicador(indicador: str, ano1: int, ano2: int, cod_ibge: int) -> str:
    """Compara um indicador entre dois anos para o mesmo município."""
    logging.info(f"Tool: comparar_indicador({indicador}, {ano1}, {ano2}, {cod_ibge})")
    
    memoria = carregar_memoria()
    memoria['ultimo_municipio'] = cod_ibge
    salvar_memoria(memoria)
    
    resultados = {}
    for ano in [ano1, ano2]:
        rgf = obter_dados_siconfi(ano, cod_ibge)
        if rgf is None:
            return f"Erro ao acessar o SICONFI para o ano {ano}."
        
        if indicador == "endividamento":
            val_divida, val_rcl = extrair_valor_divida_rcl(rgf)
            if val_divida is not None and val_rcl is not None and val_rcl != 0:
                resultados[ano] = (val_divida / val_rcl) * 100
            else:
                resultados[ano] = None
        elif indicador == "pessoal":
            dtp = rgf[
                (rgf['anexo'].str.contains('Anexo 06', na=False)) &
                (rgf['coluna'].str.contains('VALOR', na=False)) &
                (rgf['conta'].str.fullmatch('Despesa Total com Pessoal - DTP', case=True, na=False))
            ]
            rcl = rgf[
                (rgf['anexo'].str.contains('Anexo 06', na=False)) &
                (rgf['conta'].str.fullmatch('Receita Corrente Líquida', case=True, na=False))
            ]
            if not dtp.empty and not rcl.empty and rcl['valor'].sum() != 0:
                resultados[ano] = (dtp['valor'].sum() / rcl['valor'].sum()) * 100
            else:
                resultados[ano] = None
        else:
            return "Indicador não reconhecido. Use 'endividamento' ou 'pessoal'."

    # Formata a resposta
    resposta = f"Comparação do indicador '{indicador}' para {cod_ibge}:\n"
    if resultados[ano1] is not None:
        resposta += f"- {ano1}: {resultados[ano1]:.2f}%\n"
    else:
        resposta += f"- {ano1}: Dados indisponíveis\n"
        
    if resultados[ano2] is not None:
        resposta += f"- {ano2}: {resultados[ano2]:.2f}%\n"
    else:
        resposta += f"- {ano2}: Dados indisponíveis\n"

    if resultados[ano1] is not None and resultados[ano2] is not None:
        variacao = resultados[ano2] - resultados[ano1]
        direcao = "aumentou" if variacao > 0 else "diminuiu"
        resposta += f"\nVariação: {variacao:+.2f} pontos percentuais (o indicador {direcao} de {ano1} para {ano2})."
        if indicador == "endividamento":
            resposta += f"\nClassificação em {ano2}: {classificar_capag(resultados[ano2])}"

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
    {
        "type": "function",
        "function": {
            "name": "consultar_rgf_bruto",
            "description": "Consulta dados brutos do RGF. Use APENAS para ver tabelas ou listas de contas.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ano": {"type": "integer", "description": "Ano da consulta"},
                    "cod_ibge": {"type": "integer", "description": "Código IBGE do município"}
                },
                "required": ["ano", "cod_ibge"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "calcular_indicador_endividamento",
            "description": "Calcula a Dívida Consolidada / RCL e a nota CAPAG (A, B ou C).",
            "parameters": {
                "type": "object",
                "properties": {
                    "ano": {"type": "integer", "description": "Ano da consulta"},
                    "cod_ibge": {"type": "integer", "description": "Código IBGE do município"}
                },
                "required": ["ano", "cod_ibge"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "calcular_limite_pessoal",
            "description": "Calcula o percentual da Despesa com Pessoal sobre a RCL e verifica o limite da LRF (54%).",
            "parameters": {
                "type": "object",
                "properties": {
                    "ano": {"type": "integer", "description": "Ano da consulta"},
                    "cod_ibge": {"type": "integer", "description": "Código IBGE do município"}
                },
                "required": ["ano", "cod_ibge"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "comparar_indicador",
            "description": "Compara um indicador ('endividamento' ou 'pessoal') entre dois anos para o mesmo município.",
            "parameters": {
                "type": "object",
                "properties": {
                    "indicador": {"type": "string", "enum": ["endividamento", "pessoal"], "description": "O indicador a ser comparado"},
                    "ano1": {"type": "integer", "description": "Primeiro ano da comparação"},
                    "ano2": {"type": "integer", "description": "Segundo ano da comparação"},
                    "cod_ibge": {"type": "integer", "description": "Código IBGE do município"}
                },
                "required": ["indicador", "ano1", "ano2", "cod_ibge"]
            }
        }
    }
]

# --- Orquestrador (Chamada ao LLM) ---
def chamar_llm(mensagens: list) -> dict:
    client = Groq(api_key=API_KEY)
    
    system_prompt = {
        "role": "system",
        "content": """Você é um analista fiscal especialista no SICONFI. 
        Use as ferramentas fornecidas para obter dados. 
        
        REGRAS DE OURO:
        1. NUNCA tente fazer cálculos matemáticos por conta própria. Use as ferramentas de cálculo.
        2. Para perguntas sobre dívida ou CAPAG, use 'calcular_indicador_endividamento'.
        3. Para perguntas sobre despesa com pessoal ou limite da LRF, use 'calcular_limite_pessoal'.
        4. Para comparar dois anos, use 'comparar_indicador'.
        5. Para ver tabelas ou dados brutos, use 'consultar_rgf_bruto'.
        6. Se o usuário não informar o código IBGE, use o 'ultimo_municipio' da memória.
        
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
            tool_call = message.tool_calls[0]
            return {
                "tool": tool_call.function.name,
                "args": json.loads(tool_call.function.arguments),
                "tool_call_id": tool_call.id
            }
        
        return {"answer": message.content}
        
    except Exception as e:
        logging.error(f"Erro na chamada do Groq: {e}")
        return {"answer": f"Desculpe, ocorreu um erro interno no modelo: {e}"}

def executar_ferramenta(nome: str, args: dict) -> str:
    if nome not in TOOLS:
        return f"Erro: Ferramenta '{nome}' não permitida."
    try:
        return TOOLS[nome]["func"](**args)
    except Exception as e:
        return f"Erro ao executar a ferramenta: {e}"

# --- Loop Principal do Agente ---
def agente(objetivo: str, max_passos: int = 5):
    logging.info(f"Novo objetivo: {objetivo}")
    
    memoria = carregar_memoria()
    contexto_inicial = f"Fatos conhecidos: {json.dumps(memoria)}" if memoria else "Nenhum fato conhecido."
    
    historico = [{"role": "user", "content": f"{contexto_inicial}\nObjetivo: {objetivo}"}]
    
    for passo in range(max_passos):
        logging.info(f"Passo {passo + 1}")
        resposta_llm = chamar_llm(historico)
        
        if "answer" in resposta_llm:
            return resposta_llm["answer"]
        
        if "tool" in resposta_llm and "args" in resposta_llm:
            nome_ferramenta = resposta_llm["tool"]
            args = resposta_llm["args"]
            tool_call_id = resposta_llm["tool_call_id"]
            
            resultado = executar_ferramenta(nome_ferramenta, args)
            logging.info(f"Resultado da ferramenta {nome_ferramenta}: {resultado[:100]}...")
            
            historico.append({
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": tool_call_id,
                    "type": "function",
                    "function": {"name": nome_ferramenta, "arguments": json.dumps(args)}
                }]
            })
            historico.append({
                "role": "tool",
                "tool_call_id": tool_call_id,
                "content": resultado
            })
        else:
            return "Erro: O modelo não retornou uma ação ou resposta válida."
    
    return "Limite de passos atingido sem conclusão."

# --- Interface do Usuário (Streamlit) ---
st.title("🤖 Agente Fiscal SICONFI")
st.caption("Pergunte sobre dívida, pessoal, receitas ou qualquer indicador do SICONFI.")

if "messages" not in st.session_state:
    st.session_state.messages = []

for message in st.session_state.messages:
    with st.chat_message(message["role"]):
        st.markdown(message["content"])

if prompt := st.chat_input("Qual sua pergunta sobre o município?"):
    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        with st.spinner("Analisando os dados do SICONFI..."):
            resposta = agente(prompt)
        st.markdown(resposta)
    
    st.session_state.messages.append({"role": "assistant", "content": resposta})
