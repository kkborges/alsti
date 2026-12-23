# Gemini Code Generator

🤖 Uma aplicação que utiliza a API do Google Gemini para gerar código de forma iterativa, com validação e correção automática de erros.

## 🎯 Características

- **Geração de Código por Etapas**: Quebra projetos complexos em etapas gerenciáveis
- **Validação Automática**: Compila/valida o código gerado automaticamente
- **Correção Iterativa**: Envia erros de volta ao Gemini para correção automática
- **Múltiplas Linguagens**: Suporta Python, JavaScript, TypeScript, Java, C#, PHP, Go, Rust, Ruby
- **Configurável**: Paths customizáveis para compiladores e interpretadores via `.env`
- **CLI Interativo**: Interface de linha de comando com feedback visual
- **Retry Logic**: Tenta corrigir erros automaticamente até o limite configurado

## 📋 Pré-requisitos

- Python 3.8 ou superior
- Chave de API do Google Gemini ([obter aqui](https://makersuite.google.com/app/apikey))
- Compiladores/interpretadores das linguagens que deseja usar (Python, Node.js, etc.)

## 🚀 Instalação

1. Clone o repositório:
```bash
git clone <repository-url>
cd alsti
```

2. Crie um ambiente virtual e instale as dependências:
```bash
python3 -m venv venv
source venv/bin/activate  # No Windows: venv\Scripts\activate
pip install -r requirements.txt
```

3. Configure as variáveis de ambiente:
```bash
python -m src.main init
```

Ou copie manualmente:
```bash
cp .env.example .env
```

4. Edite o arquivo `.env` e adicione sua chave da API do Gemini:
```env
GEMINI_API_KEY=sua_chave_api_aqui
```

5. Configure os paths dos compiladores/interpretadores no `.env` (opcional; sem eles, usa o comando encontrado no PATH):
```env
BIN_PYTHON=/usr/bin/python3
BIN_NODE=/usr/bin/node
# ... outros paths
```

## 💻 Uso

### Modo 1: Gerar projeto a partir de arquivo JSON

Crie um arquivo JSON descrevendo seu projeto (veja `examples/` para referência):

```json
{
  "description": "Descrição geral do projeto",
  "language": "python",
  "steps": [
    {
      "name": "Nome da Etapa",
      "description": "Descrição detalhada do que gerar",
      "language": "python",
      "filename": "output.py",
      "dependencies": []
    }
  ]
}
```

Execute a geração:
```bash
python -m src.main generate examples/simple_calculator.json
```

### Modo 2: Geração Rápida (arquivo único)

Para gerar rapidamente um único arquivo:
```bash
python -m src.main quick \
  --description "Create a REST API with Flask for user management" \
  --language python \
  --filename api.py
```

### Modo 3: Validar (e corrigir) um projeto já gerado

```bash
# valida e pede ao Gemini para corrigir o que falhar
python -m src.main validate generated/sales_control_system

# só relata os problemas, sem chamar o Gemini
python -m src.main validate generated/sales_control_system --no-fix
```

Nos comandos `generate` e `quick`, a validação do projeto roda automaticamente no fim. Use `--skip-project-validation` para pular.

## ✅ Validação do Projeto Inteiro

Verificar só a sintaxe de cada arquivo deixa passar os erros mais comuns: um import que aponta para um nome que não existe em outro arquivo, um pacote usado sem constar no `requirements.txt` ou um teste que falha. Por isso, depois de gerar todas as etapas, o projeto é validado como um todo:

1. **Instala as dependências** num lugar isolado, dentro do próprio projeto: `.venv` (Python), `node_modules` (Node), `vendor/` (PHP/Ruby), `target/` (Rust/Maven).
2. **Importa ou compila todos os arquivos juntos**, o que pega erros entre arquivos.
3. **Roda os testes do projeto**, se houver.

Enquanto alguma verificação falhar, o erro e os arquivos envolvidos vão para o Gemini. Ele devolve os arquivos a alterar, com o conteúdo completo, e as verificações rodam de novo (até `PROJECT_FIX_ATTEMPTS` rodadas). Uma correção pode mexer em vários arquivos de uma vez, por exemplo no import de um model e no `requirements.txt`. O Gemini também recebe as correções já tentadas, para não repetir a mesma. Ele não pode gravar fora da pasta do projeto, nem em `.venv`, `node_modules` e semelhantes.

| Linguagem | Verificações |
|---|---|
| Python | cria `.venv`, `pip install -r requirements.txt`, importa cada módulo, `pytest` (se houver `test_*.py`) |
| Node / TypeScript | `npm install`, `tsc --noEmit` (se houver `.ts`), `npm run build` e `npm test` (se definidos no `package.json`) |
| Java | `mvn test` (com `pom.xml`), `gradle build` (com `build.gradle`) ou `javac` de todos os arquivos juntos |
| Go | `go mod tidy`, `go build ./...`, `go vet ./...`, `go test ./...` (com `go.mod`) |
| Rust | `cargo build`, `cargo test` (com `Cargo.toml`) |
| PHP | `composer install`, `php -l` em todos os arquivos, `phpunit` (se houver) |
| Ruby | `bundle install`, `ruby -c` em todos os arquivos, `rspec` (se houver `spec/`) |
| C# | `dotnet build`, `dotnet test` (com `.csproj`/`.sln`) |

Problemas de ambiente (ferramenta ausente, sem rede, instalação que estourou o tempo) não são enviados ao Gemini: a validação para e diz o que falta.

O resultado fica em `generated/<projeto>/VALIDATION_REPORT.md`: as verificações, o erro final (se houver) e o que cada rodada de correção alterou.

> ⚠️ **Segurança:** a validação **executa o código gerado** (imports, builds, testes) e **instala os pacotes escolhidos pelo Gemini** na sua máquina. Prefira rodar numa máquina virtual ou num container. Para desligar: `PROJECT_VALIDATION=false` no `.env` ou `--skip-project-validation`.

## 📁 Estrutura do Projeto

```
alsti/
├── .env.example              # Template de configuração
├── .env                      # Configuração (não commitado)
├── requirements.txt          # Dependências Python
├── README.md                # Este arquivo
├── src/                     # Código-fonte
│   ├── __init__.py
│   ├── main.py              # CLI principal
│   ├── config.py            # Gerenciamento de configuração
│   ├── gemini_client.py     # Cliente da API Gemini
│   ├── code_validator.py    # Validador de sintaxe por arquivo
│   ├── project_validator.py # Validação e correção do projeto inteiro
│   └── code_generator.py    # Orquestrador
├── tests/                   # Testes automatizados (pytest)
├── examples/                # Projetos de exemplo
│   ├── simple_calculator.json
│   └── sales_control_system.json
└── generated/               # Código gerado (criado automaticamente)
```

## 🎮 Exemplos

### Exemplo 1: Calculadora Simples

```bash
python -m src.main generate examples/simple_calculator.json
```

Este exemplo gera:
- `calculator.py`: Módulo com operações aritméticas
- `test_calculator.py`: Testes unitários
- `calculator_cli.py`: Interface de linha de comando

### Exemplo 2: Sistema de Controle de Vendas

```bash
python -m src.main generate examples/sales_control_system.json
```

Este exemplo gera um sistema completo de controle de vendas com:
- Modelos de banco de dados (usuários, produtos, fornecedores, etc.)
- Serviços de autenticação e CRUD
- API REST com Flask
- Gestão de inventário e vendas

### Exemplo 3: Geração Rápida

```bash
python -m src.main quick \
  -d "Create a FastAPI endpoint for user authentication with JWT" \
  -l python \
  -f auth_api.py
```

## ⚙️ Configuração

### Variáveis de Ambiente (.env)

#### Configuração da API Gemini
- `GEMINI_API_KEY`: Sua chave da API (obrigatório)
- `GEMINI_MODEL`: Modelo a usar (padrão: `gemini-3.8-flash`; veja a [lista de modelos atuais](https://ai.google.dev/gemini-api/docs/models))
- `GEMINI_API_RETRIES`: Novas tentativas em caso de limite de requisições (429) ou erro do servidor (5xx), com espera crescente (padrão: `4`)

Erros da API que não se resolvem tentando de novo (chave inválida, modelo inexistente) interrompem a geração com uma dica do que corrigir; eles nunca são enviados ao Gemini como se fossem erro no código.

#### Paths das Linguagens
Configure os paths para os compiladores/interpretadores (opcional; sem eles, usa o comando encontrado no PATH):
- `BIN_PYTHON`, `BIN_PIP`
- `BIN_NODE`, `BIN_NPM`, `BIN_NPX`
- `BIN_JAVA`, `BIN_JAVAC`, `BIN_MAVEN`, `BIN_GRADLE`
- `BIN_DOTNET`
- `BIN_PHP`, `BIN_COMPOSER`
- `BIN_GO`
- `BIN_CARGO`, `BIN_RUSTC`
- `BIN_RUBY`, `BIN_GEM`, `BIN_BUNDLE`

> **Por que `BIN_`?** Os nomes antigos (`NODE_PATH`, `GEM_PATH`, `BUNDLE_PATH`, `PIP_PATH`…) já são variáveis que o Node, o RubyGems, o Bundler e o pip leem com outro significado. Os nomes antigos ainda funcionam dentro do `.env`, com um aviso, mas devem ser renomeados. O `.env` também não é mais copiado para o ambiente dos compiladores.

Se um compilador não for encontrado, a etapa para com um "problema de ambiente", sem gastar tentativas do Gemini.

#### Configuração de Saída
- `GENERATED_CODE_DIR`: Diretório para código gerado (padrão: `./generated`)
- `MAX_RETRY_ATTEMPTS`: Máximo de tentativas de correção (padrão: `5`)
- `VALIDATION_TIMEOUT`: Timeout para validação em segundos (padrão: `30`; também é o limite para importar cada módulo Python)

#### Validação do Projeto Inteiro
- `PROJECT_VALIDATION`: Valida o projeto todo ao final da geração (padrão: `true`)
- `PROJECT_FIX_ATTEMPTS`: Rodadas de correção do projeto pelo Gemini (padrão: `5`)
- `INSTALL_TIMEOUT`: Segundos para instalar dependências (padrão: `600`)
- `TEST_TIMEOUT`: Segundos para builds e testes (padrão: `300`)

#### Logging
- `LOG_LEVEL`: Nível de log (padrão: `INFO`)
- `LOG_FILE`: Arquivo de log (padrão: `./gemini-code-generator.log`)

## 🔄 Como Funciona

1. **Planejamento**: Você define as etapas do projeto em um arquivo JSON
2. **Criação da pasta**: Sistema cria uma subpasta em `generated/` para o projeto
3. **Geração**: O Gemini gera o código para cada etapa
4. **Validação do arquivo**: A sintaxe de cada arquivo é verificada pelo compilador/interpretador
5. **Correção**: Se houver erros, o código e o erro são enviados de volta ao Gemini
6. **Iteração**: O processo se repete até o código estar válido ou atingir o limite de tentativas
7. **Salvamento**: O código válido é salvo em `generated/<project_name>/`
8. **Validação do projeto**: Dependências instaladas, todos os arquivos importados/compilados juntos e testes executados, com correção pelo Gemini enquanto algo falhar (veja [Validação do Projeto Inteiro](#-validação-do-projeto-inteiro))

### 🎯 Garantia de Conteúdo Específico por Arquivo

O sistema instrui o Gemini a:
- Gerar **APENAS** o código relevante para cada arquivo específico
- **NÃO misturar** código de diferentes responsabilidades
- Manter **separação de responsabilidades** (config, models, routes, etc.)
- Cada arquivo deve ter uma **responsabilidade única e clara**

## 🛠️ Desenvolvimento

### Estrutura de Módulos

- **config.py**: Carrega e gerencia configurações do `.env`
- **gemini_client.py**: Interage com a API do Gemini
- **code_validator.py**: Verifica a sintaxe de cada arquivo
- **project_validator.py**: Valida o projeto inteiro (dependências, imports/build, testes) e conduz as rodadas de correção
- **code_generator.py**: Orquestra o processo de geração com retry logic
- **main.py**: Interface CLI usando Click

### Testes

```bash
python -m pytest                   # tudo (alguns testes instalam pacotes do PyPI/npm)
python -m pytest -m "not network"  # sem acesso à internet
```

### Adicionar Suporte para Nova Linguagem

1. Adicione a linguagem ao enum `Language` em `code_validator.py`
2. Implemente método `_validate_<language>` em `CodeValidator`
3. Adicione paths necessários no `.env.example`

## 📝 Formato do Arquivo de Projeto

```json
{
  "name": "my_project",
  "description": "Descrição geral do projeto",
  "language": "python",
  "steps": [
    {
      "name": "Nome descritivo",
      "description": "O que gerar (quanto mais detalhado, melhor)",
      "language": "python",
      "filename": "caminho/arquivo.py",
      "dependencies": ["arquivo1.py", "arquivo2.py"]
    }
  ]
}
```

### Campos:

- **name** (opcional): Nome da pasta do projeto. Se não fornecido, usa o nome do arquivo JSON
  - Exemplo: `"name": "calculator"` → código salvo em `generated/calculator/`
- **description**: Descrição geral do projeto (contexto para o Gemini)
- **language**: Linguagem padrão (pode ser sobrescrita por etapa)
- **steps**: Array de etapas a executar em ordem
  - **name**: Nome da etapa (para display)
  - **description**: Prompt detalhado para o Gemini (seja MUITO específico sobre o que deve ir neste arquivo)
  - **language**: Linguagem específica desta etapa
  - **filename**: Nome/caminho do arquivo a ser gerado (relativo à pasta do projeto)
  - **dependencies**: Arquivos de outras etapas (para contexto)

### 📁 Organização dos Arquivos Gerados

Cada projeto é salvo em sua própria subpasta dentro de `generated/`:

```
generated/
├── calculator/          # Projeto da calculadora
│   ├── calculator.py
│   ├── test_calculator.py
│   └── calculator_cli.py
├── sales_control_system/  # Sistema de vendas
│   ├── database.py
│   ├── models/
│   │   ├── user.py
│   │   └── product.py
│   ├── routes/
│   │   └── user_routes.py
│   └── app.py
└── my_api/              # Outro projeto
    └── api.py
```

**Importante**: O nome da pasta é determinado por:
1. Campo `"name"` no JSON (se fornecido)
2. Nome do arquivo JSON sem extensão (se `name` não fornecido)
3. Slug gerado da descrição (como fallback)

## 🐛 Troubleshooting

### Erro: "GEMINI_API_KEY not found"
- Verifique se o arquivo `.env` existe
- Verifique se `GEMINI_API_KEY` está definido no `.env`
- Certifique-se de que a chave não está como `your_gemini_api_key_here`

### Erro: "Command not found" ou "Validation failed"
- Verifique se o compilador/interpretador está instalado
- Configure o path correto no `.env`
- Teste manualmente: `python3 --version`, `node --version`, etc.

### Erro 404 / modelo não encontrado
- O modelo em `GEMINI_MODEL` foi desligado ou o nome está errado. Escolha um da [lista de modelos atuais](https://ai.google.dev/gemini-api/docs/models).

### Código gerado continua falhando
- A última versão que falhou fica em `generated/<projeto>/_failed/` para inspeção
- Aumente `MAX_RETRY_ATTEMPTS` no `.env`
- Torne a descrição da etapa mais específica e detalhada
- Verifique os logs em `gemini-code-generator.log`
- Considere quebrar a etapa em etapas menores

### Timeout na validação
- Aumente `VALIDATION_TIMEOUT` no `.env`
- Simplifique o código gerado (etapas menores)

## 📄 Licença

Ver arquivo [LICENSE](LICENSE).

## 🤝 Contribuindo

Contribuições são bem-vindas! Sinta-se à vontade para:
- Reportar bugs
- Sugerir novas funcionalidades
- Adicionar suporte para novas linguagens
- Melhorar a documentação

## 🔗 Links Úteis

- [Google Gemini API](https://ai.google.dev/)
- [Obter chave API](https://makersuite.google.com/app/apikey)
- [Documentação do Gemini](https://ai.google.dev/docs)

## ✨ Exemplos de Uso

### Criar um CRUD completo
```bash
python -m src.main quick \
  -d "Create a complete CRUD API with FastAPI for a todo list application, including SQLAlchemy models, Pydantic schemas, and all CRUD endpoints" \
  -l python \
  -f todo_api.py
```

### Gerar testes automatizados
```bash
python -m src.main quick \
  -d "Create comprehensive pytest tests for a user authentication module" \
  -l python \
  -f test_auth.py
```

## 📊 Logs e Debugging

Os logs são salvos em `gemini-code-generator.log` e incluem:
- Tentativas de geração
- Erros de compilação
- Respostas do Gemini
- Validações

Para aumentar o nível de detalhe dos logs, altere no `.env`:
```env
LOG_LEVEL=DEBUG
```

---

Feito com ❤️ usando Google Gemini AI
