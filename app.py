import streamlit as st
import json
import logging
import os
import pandas as pd
from pathlib import Path
from groq import Groq

# --- Configurações Iniciais ---
st.set_page_config(page_title="Agente Fiscal SICONFI", page_icon="🤖", layout="wide")

# Configuração de Logs (para monitoramento no Streamlit Cloud)
logging.basicConfig(
    filename="agent.log",
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

# Recupera a chave da API dos Secrets do Streamlit
try:
    API_KEY = st.secrets["GROQ_SICONFI_API_KEY"]
except Exception:
    # Fallback para teste local (variável de ambiente)
    API_KEY = os.environ.get("GROQ_SICONFI_API_KEY", "")

# --- Memória (Longo Prazo) ---
MEMORY_FILE = Path("memory.json")

def carregar_memoria():
    if MEMORY_FILE.exists():
        return json.loads(MEMORY_FILE.read_text())
    return {}

def salvar_memoria(memoria):
    MEMORY_FILE.write_text(json.dumps(memoria, indent=2))

# --- Funções das Ferramentas (Tools) ---

def consultar_rgf_bruto(ano: int, cod_ibge: int) -> str:
    """Busca dados brutos do RGF (usado para consultas específicas)."""
    logging.info(f"Tool: consultar_rgf_bruto(ano={ano}, cod_ibge={cod_ibge})")
    try:
        from siconfipy import get_fiscal
        dados = get_fiscal(year=[ano], period=[3], cod=cod_ibge)
        
        # Filtra apenas a conta de Despesa com Pessoal para não sobrecarregar o contexto
        dados = dados[dados['conta'].str.contains('PESSOAL', case=False, na=False)]
        
        # Prioriza a linha de totalização
        if 'coluna' in dados.columns:
            totais = dados[dados['coluna'].str.contains('ÚLTIMOS 12 MESES', case=False, na=False)]
            if not totais.empty:
                dados = totais

        if dados.empty:
            return f"Não foram encontrados dados de pessoal no RGF para {cod_ibge} em {ano}."

        resumo = dados[['conta', 'valor']].head(5).to_string()
        return f"Dados brutos do RGF para {cod_ibge} em {ano}:\n{resumo}"
    except Exception as e:
        return f"Erro ao consultar RGF: {e}"

def calcular_indicador_endividamento(ano: int, cod_ibge: int) -> str:
    """Calcula a Dívida Consolidada / RCL e a nota CAPAG."""
    logging.info(f"Tool: calcular_indicador_endividamento(ano={ano}, cod_ibge={cod_ibge})")
    try:
        from siconfipy import get_fiscal
        rgf = get_fiscal(year=[ano], period=[3], cod=cod_ibge)
        
        # Extração da Dívida (Anexo 02)
        divida = rgf[
            (rgf['anexo'].str.contains('Anexo 02', na=False, case=False)) &
            (rgf['conta'].str.contains('DÍVIDA CONSOLIDADA', case=False, na=False)) &
            (~rgf['conta'].str.contains('LÍQUIDA', case=False, na=False))
        ]
        
        # Extração da RCL (Anexo 02 ou 06)
        rcl = rgf[
            (rgf['anexo'].str.contains('Anexo 0[26]', regex=True, na=False, case=False)) &
            (rgf['conta'].str.contains('RECEITA CORRENTE LÍQUIDA - RCL', case=False, na=False))
        ]
        
        if divida.empty or rcl.empty:
            return f"Dados de Dívida ou RCL não encontrados no SICONFI para {cod_ibge} em {ano}."
            
        valor_divida = divida['valor'].max()
        valor_rcl = rcl['valor'].max()
        
        if valor_rcl == 0:
            return "RCL igual a zero. Não é possível calcular o indicador."
            
        percentual = (valor_divida / valor_rcl) * 100
        
        # Classificação CAPAG
        if percentual < 60:
            nota = "A (Excelente)"
        elif percentual <= 100:
            nota = "B (Atenção)"
        else:
            nota = "C (Crítico)"
            
        return (f"Indicador de Endividamento (CAPAG) para {cod_ibge} em {ano}:\n"
                f"- Dívida Consolidada: R$ {valor_divida:,.2f}\n"
                f"- RCL: R$ {valor_rcl:,.2f}\n"
                f"- Percentual: {percentual:.2f}%\n"
                f"- Classificação: {nota}")
    except Exception as e:
        return f"Erro ao calcular endividamento: {e}"

def calcular_limite_pessoal(ano: int, cod_ibge: int) -> str:
    """Calcula o percentual da DTP sobre a RCL e verifica o limite da LRF."""
    logging.info(f"Tool: calcular_limite_pessoal(ano={ano}, cod_ibge={cod_ibge})")
    try:
        from siconfipy import get_fiscal
        rgf = get_fiscal(year=[ano], period=[3], cod=cod_ibge)
        
        # Extração da DTP
        dtp = rgf[
            (rgf['anexo'].str.contains('Anexo 06', na=False)) &
            (rgf['coluna'].str.contains('VALOR', na=False)) &
            (rgf['conta'].str.fullmatch('Despesa Total com Pessoal - DTP', case=True, na=False))
        ]
        
        # Extração da RCL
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
    except Exception as e:
        return f"Erro ao calcular limite de pessoal: {e}"

# --- Registro das Ferramentas (Allow-list) ---
TOOLS = {
    "consultar_rgf_bruto": {"func": consultar_rgf_bruto},
    "calcular_indicador_endividamento": {"func": calcular_indicador_endividamento},
    "calcular_limite_pessoal": {"func": calcular_limite_pessoal}
}

# --- Schema das Ferramentas para o LLM (Groq) ---
TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "consultar_rgf_bruto",
            "description": "Consulta dados brutos do RGF. Use APENAS para ver tabelas ou listas de contas.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ano": {"type": "integer", "description": "Ano da consulta (ex: 2023)"},
                    "cod_ibge": {"type": "integer", "description": "Código IBGE do município (ex: 3169307)"}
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
    }
]

# --- Orquestrador (Chamada ao LLM) ---
def chamar_llm(mensagens: list) -> dict:
    """Conecta ao Groq e gerencia o tool calling."""
    client = Groq(api_key=API_KEY)
    
    system_prompt = {
        "role": "system",
        "content": """Você é um analista fiscal especialista no SICONFI. 
        Use as ferramentas fornecidas para obter dados. 
        
        REGRAS DE OURO:
        1. NUNCA tente fazer cálculos matemáticos (somas, médias, percentuais) por conta própria. Use as ferramentas de cálculo fornecidas.
        2. Para perguntas sobre dívida ou CAPAG, use 'calcular_indicador_endividamento'.
        3. Para perguntas sobre despesa com pessoal ou limite da LRF, use 'calcular_limite_pessoal'.
        4. Para ver tabelas ou dados brutos, use 'consultar_rgf_bruto'.
        
        Se você já tem a resposta final, responda em texto simples."""
    }
    
    mensagens_completas = [system_prompt] + mensagens
    
    try:
        response = client.chat.completions.create(
            model="openai/gpt-oss-120b", # Modelo atualizado da Groq
            messages=mensagens_completas,
            tools=TOOLS_SCHEMA,
            tool_choice="auto",
            max_tokens=1024,
            temperature=0.1
        )
        
        message = response.choices[0].message
        
        # Verifica se o LLM decidiu chamar uma ferramenta
        if message.tool_calls:
            tool_call = message.tool_calls[0]
            return {
                "tool": tool_call.function.name,
                "args": json.loads(tool_call.function.arguments),
                "tool_call_id": tool_call.id # Guarda o ID para a resposta
            }
        
        return {"answer": message.content}
        
    except Exception as e:
        logging.error(f"Erro na chamada do Groq: {e}")
        return {"answer": f"Desculpe, ocorreu um erro interno no modelo: {e}"}

def executar_ferramenta(nome: str, args: dict) -> str:
    """Executa uma ferramenta se ela estiver na allow-list."""
    if nome not in TOOLS:
        return f"Erro: Ferramenta '{nome}' não permitida."
    try:
        return TOOLS[nome]["func"](**args)
    except Exception as e:
        return f"Erro ao executar a ferramenta: {e}"

# --- Loop Principal do Agente ---
def agente(objetivo: str, max_passos: int = 5):
    """Loop que gerencia a interação entre o LLM e as ferramentas."""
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
            
            # Adiciona a chamada da ferramenta ao histórico (formato OpenAI)
            historico.append({
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": tool_call_id,
                    "type": "function",
                    "function": {"name": nome_ferramenta, "arguments": json.dumps(args)}
                }]
            })
            # Adiciona o resultado da ferramenta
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
st.caption("Pergunte sobre dívida, pessoal, receitas ou qualquer indicador do SICONFI. Ex: 'Qual a dívida de Três Corações (3169307) em 2024?'")

# Inicializa o histórico de mensagens no session_state
if "messages" not in st.session_state:
    st.session_state.messages = []

# Exibe o histórico de mensagens anteriores
for message in st.session_state.messages:
    with st.chat_message(message["role"]):
        st.markdown(message["content"])

# Campo de entrada do chat
if prompt := st.chat_input("Qual sua pergunta sobre o município?"):
    # Adiciona e exibe a mensagem do usuário
    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    # Chama o agente e exibe a resposta
    with st.chat_message("assistant"):
        with st.spinner("Analisando os dados do SICONFI..."):
            resposta = agente(prompt)
        st.markdown(resposta)
    
    # Salva a resposta no histórico
    st.session_state.messages.append({"role": "assistant", "content": resposta})
