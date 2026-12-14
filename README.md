# Agente Fiscal inteligente para análise do SICONFI

### Introdução

A análise das contas públicas municipais esbarra em dois obstáculos: a complexidade técnica dos relatórios (RGF, RREO, DCA) 
e a dispersão dos dados em múltiplos anexos, contas contábeis e exercícios. Extrair manualmente indicadores como *Dívida Consolidada*, 
*Despesa Total com Pessoal*, *Liquidez Corrente* ou *Resultado Primário* — e ainda interpretá-los à luz do Manual de Análise Fiscal do Tesouro Nacional — é 
um trabalho demorado e propenso a erros.

Com esse problema em mente, desenvolvi o Agente Fiscal SICONFI: um assistente conversacional que recebe perguntas em linguagem natural, consulta 
os dados oficiais do SICONFI por meio de um conjunto de ferramentas especializadas e devolve respostas estruturadas, com valores, fontes e interpretação
técnica.

Neste artigo, exploramos o código, explicando a arquitetura, os métodos, as funções e as decisões tomadas.

### Arquitetura geral

O projeto segue o padrão clássico de Agente com **Tool Calling**:

┌─────────────────┐       ┌──────────────┐       ┌─────────────────┐
│   Usuário       │──────▶│  Streamlit   │──────▶│  LLM (Groq)     │
│ (pergunta NLP)  │       │  (UI/UX)     │       │  gpt-oss-120b   │
└─────────────────┘       └──────────────┘       └────────┬────────┘
                                                          │
                                                          ▼
┌─────────────────┐       ┌──────────────┐       ┌─────────────────┐
│   SICONFI       │◀──────│  siconfipy   │◀──────│  Ferramentas    │
│   IBGE API      │       │  + requests  │       │  (16 tools)     │
└─────────────────┘       └──────────────┘       └─────────────────┘
