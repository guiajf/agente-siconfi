import streamlit as st
import json
import logging
from pathlib import Path
import os
from groq import Groq

# --- Configuração ---
# O Streamlit Cloud fornece a chave via st.secrets ou variável de ambiente.
# Para testar localmente, você pode definir a variável de ambiente GROQ_API_KEY.

API_KEY = st.secrets["GROQ_SICONFI_API_KEY"]

MEMORY_FILE = Path("memory.json")
LOG_FILE = "agent.log"

logging.basicConfig(
    filename=LOG_FILE,
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

# --- Memória (Longo Prazo) ---
def carregar_memoria():
    if MEMORY_FILE.exists():
        return json.loads(MEMORY_FILE.read_text())
    return {}

def salvar_memoria(memoria):
    MEMORY_FILE.write_text(json.dumps(memoria, indent=2))

# --- Ferramentas (Tools) ---
def consultar_rgf(ano: int, cod_ibge: int) -> str:
    """Busca dados do Relatório de Gestão Fiscal (RGF) no SICONFI."""
    try:
        from siconfipy import get_fiscal
        dados = get_fiscal(year=[ano], period=[3], cod=cod_ibge)
        
        # --- FILTRO CORRETIVO AQUI ---
        # Tenta filtrar apenas a linha de totalização de 12 meses
        # (O nome exato da coluna pode variar; use o diagnóstico para confirmar)
        if 'coluna' in dados.columns:
            dados_totais = dados[dados['coluna'].str.contains('ÚLTIMOS 12 MESES|TOTAL', case=False, na=False)]
            if not dados_totais.empty:
                dados = dados_totais
        # -----------------------------

        resumo = dados[['conta', 'valor']].head(10).to_string()
        return f"Dados do RGF para {cod_ibge} em {ano}:\n{resumo}"
    except Exception as e:
        return f"Erro ao consultar RGF: {e}"

# Lista de ferramentas permitidas (Allow-list)
TOOLS = {
    "consultar_rgf": {
        "func": consultar_rgf,
        "description": "Consulta dados do RGF (Relatório de Gestão Fiscal) no SICONFI. Requer 'ano' (int) e 'cod_ibge' (int)."
    }
}

# Definição das ferramentas no formato JSON esperado pela Groq/OpenAI
TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "consultar_rgf",
            "description": "Consulta dados do RGF (Relatório de Gestão Fiscal) no SICONFI.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ano": {"type": "integer", "description": "Ano da consulta (ex: 2023)"},
                    "cod_ibge": {"type": "integer", "description": "Código IBGE do município (ex: 3169307)"}
                },
                "required": ["ano", "cod_ibge"]
            }
        }
    }
]

# --- Orquestrador ---
def chamar_llm(mensagens: list) -> dict:
    """
    Conecta ao Groq e gerencia o tool calling nativo da API OpenAI-compatible.
    Retorna um dicionário com 'tool' e 'args' ou 'answer'.
    """
    client = Groq(api_key=API_KEY)
    
    # Prompt de sistema que define o comportamento do agente
    system_prompt = {
        "role": "system",
        "content": """Você é um analista fiscal especialista no SICONFI. 
        Use as ferramentas fornecidas para obter dados. 
        
        REGRA IMPORTANTE: 
        - Se o usuário pedir um valor total de despesa com pessoal, NÃO tente somar os valores mensais. 
        - Use a ferramenta 'consultar_rgf' e, na resposta, procure a linha que contenha 'TOTAL (ÚLTIMOS 12 MESES)' ou 'DTP'.
        - Se o usuário pedir outros totais, use a ferramenta para buscar os dados e retorne o valor da linha de totalização correspondente.
        
        Se você já tem a resposta final, responda em texto simples."""
    }
    
    mensagens_completas = [system_prompt] + mensagens
    
    try:
        # Chamada à API do Groq com suporte a ferramentas
        response = client.chat.completions.create(
            model="openai/gpt-oss-120b",  # Modelo robusto da Groq (ou llama3-8b-8192)
            messages=mensagens_completas,
            tools=TOOLS_SCHEMA,
            tool_choice="auto", # O modelo decide quando chamar a ferramenta
            max_tokens=1024,
            temperature=0.1
        )
        
        message = response.choices[0].message
        
        # Verifica se o LLM decidiu chamar uma ferramenta
        if message.tool_calls:
            tool_call = message.tool_calls[0]
            return {
                "tool": tool_call.function.name,
                "args": json.loads(tool_call.function.arguments)
            }
        
        # Se não chamou ferramenta, é a resposta final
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

# --- Loop Principal ---
def agente(objetivo: str, max_passos: int = 5):
    logging.info(f"Novo objetivo: {objetivo}")
    memoria = carregar_memoria()
    contexto_inicial = f"Fatos conhecidos: {json.dumps(memoria)}" if memoria else "Nenhum fato conhecido."
    historico = [{"role": "user", "content": f"{contexto_inicial}\nObjetivo: {objetivo}"}]
    
    for passo in range(max_passos):
        print(f"\n--- Passo {passo + 1} ---")
        resposta_llm = chamar_llm(historico)
        print(f"LLM decidiu: {resposta_llm}")
        
        if "answer" in resposta_llm:
            return resposta_llm["answer"]
        
        if "tool" in resposta_llm and "args" in resposta_llm:
            nome_ferramenta = resposta_llm["tool"]
            args = resposta_llm["args"]
            
            resultado = executar_ferramenta(nome_ferramenta, args)
            print(f"Resultado da ferramenta: {resultado[:200]}...")
            
            # Adiciona a chamada da ferramenta e o resultado ao histórico
            # A API do Groq exige que a mensagem do assistente com tool_calls seja incluída
            historico.append({
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call_1", # ID fictício para simplificar o loop manual
                    "type": "function",
                    "function": {"name": nome_ferramenta, "arguments": json.dumps(args)}
                }]
            })
            historico.append({
                "role": "tool",
                "tool_call_id": "call_1",
                "content": resultado
            })
        else:
            return "Erro: O modelo não retornou uma ação ou resposta válida."
    
    return "Limite de passos atingido sem conclusão."

# --- Execução ---
# --- Interface do Usuário (Streamlit) ---

st.title("🤖 Agente Fiscal SICONFI")
st.caption("Pergunte sobre dívida, pessoal, receitas ou qualquer indicador do SICONFI.")

# Inicializa o histórico de mensagens no session_state (persiste entre reruns)
if "messages" not in st.session_state:
    st.session_state.messages = []

# Exibe o histórico de mensagens anteriores
for message in st.session_state.messages:
    with st.chat_message(message["role"]):
        st.markdown(message["content"])

# Campo de entrada do chat (substitui o input())
if prompt := st.chat_input("Qual sua pergunta sobre o município?"):
    # Adiciona e exibe a mensagem do usuário
    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    # Chama o agente e exibe a resposta
    with st.chat_message("assistant"):
        with st.spinner("Analisando..."):
            resposta = agente(prompt)  # Chama a função que você já criou
        st.markdown(resposta)
    
    # Salva a resposta no histórico
    st.session_state.messages.append({"role": "assistant", "content": resposta})
