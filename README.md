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


O modelo não calcula nada sozinho — ele decide qual ferramenta chamar, com quais argumentos, e o **Python** executa. Essa separação entre raciocínio (**LLM**) e execução (**Python**) é o que garante confiabilidade contábil: os números vêm sempre da fonte oficial.

### Stack tecnológica

| Componente | Função |
| :--- | :--- |
| Streamlit | Interface web (chat, sidebar, abas, cache) |
| Groq API | Hospedagem do LLM (`openai/gpt-oss-120b`) com suporte nativo a tool calling |
| siconfipy | Extração programática de RGF, RREO e DCA |
| API do IBGE | Lista dinâmica de estados e municípios |
| Pandas + Regex | Filtragem e limpeza das contas contábeis |
| JSON | Persistência de memória entre sessões (`memory.json`) |
| Logging | Rastreabilidade das chamadas (`agent.log`) |

### As ferramentas do agente

Cada ferramenta é uma função Python pura, com assinatura tipada e registrada em dois lugares: no dicionário TOOLS (para execução) e no TOOLS_SCHEMA (para o LLM saber como chamá-la).

**1. Ferramentas de endividamento e pessoal (RGF)**
calcular_indicador_endividamento — calcula DC/RCL e classifica na CAPAG (A < 60%, B 60–100%, C > 100%, conforme Portaria MF 1.583/2023).
calcular_limite_pessoal — calcula DTP/RCL e verifica o limite de 54% da LRF (art. 20, III, 'b').
comparar_indicador — compara endividamento ou pessoal entre dois exercícios, retornando a variação em pontos percentuais.
consultar_rgf_bruto — devolve as contas de pessoal do RGF para inspeção detalhada.

**2. Ferramentas de dívida detalhada (RGF Anexo 02)**
consultar_precatorios — estoque por categoria (anteriores/posteriores a 05/05/2000).
consultar_restos_a_pagar — RAP processados e não processados.
consultar_divida_detalhada — DC, DCL, deduções (disponibilidade de caixa, haveres financeiros).

**3. Ferramentas de balanço e liquidez (DCA)**
consultar_balanco_patrimonial — Ativo Total, Circulante, Passivo e PL.
consultar_liquidez — índice de liquidez corrente (AC/PC).

**4. Ferramentas orçamentárias (RREO)**
consultar_receitas_despesas — receitas arrecadadas vs. despesas empenhadas.
consultar_composicao_receitas - breakdown por categoria econômica (tributárias, transferências, contribuições etc.).
consultar_despesas_por_funcao — Educação, Saúde, Assistência Social, Urbanismo…
consultar_investimentos — grupo 4 (natureza de despesa).
calcular_resultado_primario — resultado acima da linha, excluindo despesas financeiras.

**5. Ferramentas de síntese**
gerar_resumo_fiscal — tabela consolidada para um intervalo de anos.
gerar_relatorio_completo — os 14 indicadores fiscais em série histórica, com interpretação estruturada (pontos fortes, riscos, recomendações).

### Metodologia: como o agente "pensa"

O loop principal (agente())

```Python
for passo in range(max_passos):
    resposta_llm = chamar_llm(historico)
    if "answer" in resposta_llm:
        return resposta_llm["answer"]
    if "tool" in resposta_llm:
        resultado = executar_ferramenta(...)
        historico.append(tool_call)
        historico.append(tool_result)

```
