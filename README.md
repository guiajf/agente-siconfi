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

![](arquitetura_siconfi_assistant.png)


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

*calcular_indicador_endividamento*: calcula DC/RCL e classifica na CAPAG (A < 60%, B 60–100%, C > 100% (Portaria MF 1.583/2023).<br>
*calcular_limite_pessoal*: calcula DTP/RCL e verifica o limite de 54% da LRF (art. 20, III, 'b').<br>
*comparar_indicador*: compara endividamento ou pessoal entre dois exercícios, retornando a variação em pontos percentuais.<br>
*consultar_rgf_bruto*: devolve as contas de pessoal do RGF para inspeção detalhada.


**2. Ferramentas de dívida detalhada (RGF Anexo 02)**

*consultar_precatorios*: estoque por categoria (anteriores/posteriores a 05/05/2000).<br>
*consultar_restos_a_pagar*: RAP processados e não processados.<br>
*consultar_divida_detalhada*: DC, DCL, deduções (disponibilidade de caixa, haveres financeiros).


**3. Ferramentas de balanço e liquidez (DCA)**

*consultar_balanco_patrimonial*: Ativo Total, Circulante, Passivo e PL.<br>
*consultar_liquidez*: índice de liquidez corrente (AC/PC).


**4. Ferramentas orçamentárias (RREO)**

*consultar_receitas_despesas*: receitas arrecadadas vs. despesas empenhadas.<br>
*consultar_composicao_receitas*: breakdown por categoria econômica (tributárias, transferências, contribuições etc.).<br>
*consultar_despesas_por_funcao*: Educação, Saúde, Assistência Social, Urbanismo.<br>
*consultar_investimentos*: grupo 4 (natureza de despesa).<br>
*calcular_resultado_primario*: resultado acima da linha, excluindo despesas financeiras.


**5. Ferramentas de síntese**

*gerar_resumo_fiscal*: tabela consolidada para um intervalo de anos.<br>
*gerar_relatorio_completo*: os 14 indicadores fiscais em série histórica, com interpretação estruturada (pontos fortes, riscos, recomendações).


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

A cada iteração, o modelo recebe o histórico completo e decide: (a) responder diretamente, ou (b) chamar uma ferramenta. O resultado da ferramenta é reinjetado no contexto, permitindo raciocínio *multi-step*.

**Detecção de loops**

Um dos problemas clássicos de agentes é o loop infinito — o modelo insiste em chamar a mesma ferramenta com os mesmos argumentos. Implementei um contador por par (*tool*, *args*) e, após 2 repetições, o agente interrompe e devolve uma mensagem explicativa ao usuário, sugerindo reformulação.

**System prompt rico em regras de domínio**

O *prompt* de sistema contém:

* Contexto atual (último município consultado, último ano fechado).
* Escopo explícito das ferramentas (evita alucinações).
* Regras de ouro ("NUNCA faça cálculos matemáticos por conta própria", "Para precatórios use consultar_precatorios, NÃO consultar_rgf_bruto").
* Instruções de formatação da resposta final (Pontos fortes / Riscos / Recomendações, sempre citando a fonte).

**Memória persistente**

O arquivo *memory.json* guarda o último município consultado, permitindo que o usuário faça perguntas como "e em 2023?" sem precisar reespecificar o ente. A memória é atualizada tanto pela sidebar quanto pelas próprias ferramentas.

### Extração robusta de dados contábeis

Um dos desafios mais interessantes foi a extração por regex das contas no **SICONFI**. Os nomes das contas variam sutilmente entre exercícios e entes ("DÍVIDA CONSOLIDADA - DC (I)", "DÍVIDA CONSOLIDADA", etc.). Criei funções auxiliares como *extrair_dc_rcl()* e *extrair_dtp_rcl()* que tentam múltiplos padrões (*fullmatch* primeiro, contains como *fallback*), garantindo resiliência.

A validação do ano fiscal fechado também é crítica:

```Python
def ultimo_ano_fechado():
    hoje = date.today()
    if (hoje.month, hoje.day) >= (4, 30):
        return hoje.year - 1
    return hoje.year - 2
```

Isso impede que o agente tente consultar dados que ainda não foram consolidados no SICONFI, uma fonte comum de erros em análises ingênuas.

### Interface Streamlit

A UI foi pensada para dois perfis de usuário:

* Aba "Guia de Uso" — onboarding com exemplos de perguntas, limitações e referências normativas.
* Aba "Chat" — interface conversacional com *st.chat_message*, *spinner* durante a análise e histórico persistente em* st.session_state*.
  
A barra lateral contém:

* Seletor cascata UF → Município (via **API** do **IBGE**, com *@st.cache_data(ttl=3600)* para evitar requisições repetidas).
* Botão de limpar conversa.
* **Disclaimer** legal em destaque, deixando claro que a ferramenta é educacional e não substitui auditoria oficial.
  
Um **rodapé** fixo com adaptação automática para o tema escuro fecha a interface.


### Limitações e lições aprendidas

* **Alucinação do LLM:** mitigada pelo system prompt restritivo e pela obrigatoriedade de tool calling para qualquer valor numérico.
* **Latência:** consultas de séries longas (ex.: 2019–2025) disparam múltiplas chamadas à API do SICONFI; o *gerar_relatorio_completo* foi criado justamente para consolidar isso em uma única extração.
* **Heterogeneidade dos dados:** alguns municípios não publicam todos os anexos; o agente trata esses casos com mensagens claras em vez de quebrar.
* **Custo de tokens:** o histórico é truncado (historico_anterior = messages[-4:-1]) para manter o contexto gerenciável.

### Próximos passos

* Deploy na Hostinger com autenticação multiusuário.
* Integração com dados do INMET para cruzar risco climático e capacidade fiscal.
* Exportação do relatório em PDF/Markdown.


### Referências técnicas e normativas

A lógica deste agente é estritamente baseada em normativos oficiais:

• Manual de Análise Fiscal([Tesouro Nacional](https://www.tesourotransparente.gov.br/publicacoes/manual-de-analise-fiscal-de-estados-e-municipios/2026/114?ano_selecionado=2026).<br>
• Lei de Responsabilidade Fiscal ([LC 101/2000](https://www.planalto.gov.br/ccivil_03/leis/lcp/lcp101.htm?spm=a2ty_o01.29997173.0.0.24f2c921Msu4KH)).<br>
• Portaria MF 1.583/2023 ([Critérios CAPAG](https://www.legisweb.com.br/legislacao/?id=453124)).<br>
• Dados extraídos via **API** oficial do **SICONFI** e **IBGE**, utilizando a biblioteca *siconfipy*.<br>
• Arquitetura de Agente baseada no padrão de [*Tool Calling*](https://developers.openai.com/api/docs/guides/function-calling) da **OpenAI** e [**UI**](https://docs.streamlit.io/develop/api-reference/chat?spm=a2ty_o01.29997173.0.0.24f2c9211uLlHQ) em *Streamlit*.

### Conclusão

O Agente Fiscal SICONFI é um exemplo prático de como **LLMs** + *tool calling* + dados públicos podem facilitar o acesso à análise técnica de alto nível. Em vez de substituir o analista, a ferramenta amplifica sua capacidade: o profissional deixa de gastar horas extraindo números e passa a focar no que realmente importa: a interpretação, o diagnóstico e a recomendação.

O código está disponível em: https://github.com/guiajf/agente-siconfi.

A aplicação está disponível em: agente-siconfi.streamlit.app.

---

Guilherme Ferreira | Análise fiscal com IA | Python • Streamlit • LLMs

#DataScience #LLM #Streamlit #FinançasPúblicas #SICONFI #GovTech #Python #ToolCalling #AnáliseFiscal #TesouroNacional

