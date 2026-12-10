# Aplicação — automação comercial

A aplicação reúne API FastAPI e interface web responsiva para catálogo, operação de balcão e administração multiempresa. Inclui cadastro de clientes com CPF/CNPJ, endereço e consentimento de marketing; produtos com grade de tamanho/cor por SKU, código de barras, NCM, CST/CSOSN, preço de custo e alíquotas informativas de ICMS, IPI, PIS e COFINS; fornecedores, funcionários, compras, estoque, pedidos, contas a pagar/receber e auditoria de acessos. As alíquotas são editáveis para referência da empresa no DF, não calculam tributos automaticamente e devem ser confirmadas com a contabilidade. O checkout online apenas envia pedido para confirmação e não processa pagamentos.

## Teste rápido com dados fictícios

Para experimentar sem instalar PostgreSQL, abra um PowerShell na raiz do repositório e inicie a API local:

```powershell
Set-Location .\application
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[test]"
python -m commercial_platform.demo
```

O comando cria e popula um banco SQLite isolado em `application\.local\demo.sqlite3` e escuta apenas em `127.0.0.1:8000`. Ele imprime o e-mail `admin@demo.example`, uma senha aleatória local e o identificador da empresa `demo`; use esses dados no painel. A senha fica somente no diretório local ignorado pelo Git, e não deve ser publicada nem reutilizada em produção.

Em outro PowerShell, inicie o frontend:

```powershell
Set-Location .\application\web
npm ci
npm run dev
```

Abra `http://localhost:3000`. Os cadastros de demonstração são reinicializados apenas se o banco local for apagado; os dados criados durante o teste permanecem nesse arquivo.

## Executar a aplicação conteinerizada localmente

Com Docker Compose instalado, na raiz do repositório:

```powershell
docker compose up --build
```

Abra `http://localhost:3000` e cadastre uma empresa ou entre com uma conta existente. A API fica disponível em `http://localhost:8000`; as migrações PostgreSQL são aplicadas ao iniciar o serviço local. Os dados ficam no volume `platform-db` e podem ser removidos com `docker compose down --volumes`.

Essa configuração é somente para desenvolvimento local: as portas publicadas aceitam conexões apenas de `127.0.0.1`, e a senha e a chave JWT padrão são valores locais de demonstração. Não use esses valores em produção nem exponha esse Compose à Internet. Para publicar o site na Lightsail, siga o [guia de deploy com Docker e HTTPS](../docs/sdd/08-deploy-lightsail-docker.md).

Na tela inicial, use **Cadastre sua empresa** para criar uma empresa e o primeiro acesso de administradora. Informe nome da empresa, identificador único, nome da administradora, e-mail e senha com pelo menos 12 caracteres. Após o cadastro, a sessão é iniciada automaticamente; os próximos acessos usam e-mail, senha e identificador da empresa. O cadastro está disponível para usuários com acesso ao serviço e não substitui controles de habilitação comercial.

## Campanhas semanais pelo WhatsApp

O painel **WhatsApp** gera uma recomendação local usando vendas concluídas dos últimos 90 dias, categoria e saldo disponível; não envia dados a um modelo de IA externo e não inventa descontos. Cada empresa configura seu próprio número/conta WhatsApp Business Cloud API, conectado pelo app Meta da plataforma. Tokens de acesso são criptografados por empresa no banco com `MARKETING_ENCRYPTION_KEY` e nunca são devolvidos pela API; o segredo e o token de verificação do app Meta ficam somente no ambiente do servidor.

Antes de ativar a automação:

1. Configure uma URL pública HTTPS em `PUBLIC_BASE_URL` e os segredos `MARKETING_ENCRYPTION_KEY`, `WHATSAPP_META_APP_SECRET` e `WHATSAPP_WEBHOOK_VERIFY_TOKEN` no `.env.lightsail`. Gere uma chave Fernet com `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`; mantenha a mesma chave no serviço `api` e `marketing-worker`.
2. Crie e aprove na Meta um template de categoria marketing com cinco variáveis de corpo, nessa ordem: nome do cliente, produto recomendado, preço, categoria e URL do catálogo. Inclua no texto “Responda SAIR para cancelar as novidades”. O nome configurado no painel deve corresponder exatamente ao template aprovado; o idioma padrão é `pt_BR`.
3. Configure na Meta o webhook `https://SEU_HOST/api/v1/webhooks/whatsapp`, usando o mesmo token de verificação e segredo do app configurados no ambiente, e assine eventos de mensagens. Respostas `SAIR`, `PARAR`, `CANCELAR`, `STOP` ou `UNSUBSCRIBE` revogam o consentimento.
4. No cadastro do cliente ou checkout, obtenha consentimento explícito e mantenha telefone válido. A lista só inclui contatos autorizados; cada cliente pode revogar pelo webhook ou pelo painel. A administradora revisa a prévia e aprova a ativação. Depois disso, o worker gera uma nova recomendação e envia uma vez por semana, às quartas-feiras às 10h (horário de Brasília).

O serviço `marketing-worker` é iniciado pelo Compose de Lightsail. As campanhas não enviam enquanto a conta, as variáveis secretas, o template aprovado e a aprovação da administradora não estiverem configurados. Sem domínio com HTTPS público, a validação do webhook da Meta e a ativação ficam indisponíveis. O status e falhas por destinatário são registrados no histórico da empresa; tokens e corpos de erro da Meta não são armazenados.

## Requisitos para PostgreSQL

- Python 3.11+
- PostgreSQL 17 (o mesmo major da infraestrutura aprovada)

## Preparar ambiente

Na raiz do repositório, no PowerShell:

```powershell
Set-Location .\application
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$env:DATABASE_URL = "postgresql+psycopg://localhost/platform_dev"
$env:JWT_SECRET_KEY = (python -c "import secrets; print(secrets.token_urlsafe(48))")
```

Configure a autenticação local do PostgreSQL sem gravar credenciais no repositório. Não use dados reais da Lisa; injete segredos de produção pelo Secrets Manager. Gere uma chave nova por ambiente e mantenha-a estável entre réplicas do mesmo ambiente.

## Migrar e iniciar

```powershell
alembic upgrade head
python -m commercial_platform.bootstrap
uvicorn commercial_platform.asgi:app --host 127.0.0.1 --port 8000
```

O comando de bootstrap solicita slug, nome comercial, e-mail e senha inicial em prompts; a senha não é passada na linha de comando. Aplique a migração antes de criar a empresa.

## Importar nota fiscal de compra

Em **Compras**, selecione **Importar NF-e XML** e escolha o arquivo `.xml` (até 2 MB). O sistema associa produtos pelo código de barras e, quando necessário, pelo SKU. Produtos ausentes são cadastrados automaticamente com a descrição, o NCM e o custo da nota; o preço de venda inicial fica igual ao custo e deve ser revisado antes de comercializar. O fornecedor é localizado pelo CPF/CNPJ ou cadastrado a partir do XML.

A importação registra a compra como recebida imediatamente, lança os itens no estoque e cria uma conta a pagar com o valor total da NF-e. Uma chave de acesso já importada não pode ser processada novamente. A leitura do XML não consulta a SEFAZ nem valida assinatura, autorização ou cancelamento da nota; confira a procedência e a situação fiscal antes de importar.

## Rotas iniciais

- `GET /health/live`: processo ativo.
- `GET /health/ready`: verifica conexão com banco.
- `POST /api/v1/auth/register`: cadastra uma empresa e sua primeira pessoa administradora e retorna a sessão autenticada.
- `POST /api/v1/auth/token`: autentica usuário, senha e slug da empresa e emite token de curta duração.
- `GET /api/v1/auth/me`: retorna o usuário e o tenant fixado no token.
- `GET /api/v1/admin/tenants/me`: exemplo de rota administrativa autenticada.
- `GET /api/v1/public/{tenant_slug}/catalog`: consulta pública, somente de produtos ativos.
- `GET /api/v1/public/{tenant_slug}`: nome comercial público da empresa.
- `GET|POST /api/v1/admin/products`: consulta e cadastro de produtos por empresa.
- `PATCH /api/v1/admin/products/{product_id}`: atualização de produto.
- `GET|POST /api/v1/admin/customers`: consulta e cadastro de clientes por empresa.
- `POST /api/v1/admin/customers/{customer_id}/marketing-consent`: registra ou revoga consentimento para novidades no WhatsApp (administradora).
- `GET|POST /api/v1/admin/marketing/settings`, `GET /api/v1/admin/marketing/preview`, `POST /api/v1/admin/marketing/automation`, `GET /api/v1/admin/marketing/campaigns`: configuração segura da conta da empresa, prévia, ativação aprovada e histórico semanal (administradora).
- `GET|POST /api/v1/webhooks/whatsapp`: verificação Meta e processamento de descadastro assinado.
- `GET|POST /api/v1/admin/suppliers`: consulta e cadastro de fornecedores.
- `GET|POST /api/v1/admin/employees`, `PATCH /api/v1/admin/employees/{membership_id}`: gestão de funcionários e acessos (administradora).
- `GET|POST /api/v1/admin/purchases`, `PATCH /api/v1/admin/purchases/{purchase_id}/status`: compras; ao receber, registra entradas de estoque e conta a pagar.
- `POST /api/v1/admin/purchases/import-nfe`: importa uma NF-e XML, cadastra produtos ausentes e registra a entrada no estoque e o contas a pagar.
- `GET|POST /api/v1/admin/finance`, `PATCH /api/v1/admin/finance/{entry_id}/settle`: lançamentos financeiros e baixa de contas.
- `GET /api/v1/admin/access-logs`: atividades autenticadas da empresa (administradora).
- `POST /api/v1/admin/products/{product_id}/inventory`: ajuste controlado de estoque.
- `GET /api/v1/admin/products/{product_id}/inventory`: histórico de movimentações.
- `GET|POST /api/v1/admin/orders` e `GET /api/v1/admin/orders/{order_id}`: criação e consulta de pedidos.
- `PATCH /api/v1/admin/orders/{order_id}/status`: transição validada de estado.
- `POST /api/v1/public/{tenant_slug}/orders`: solicita pedido pelo catálogo; requer nome, telefone ou e-mail e modalidade de retirada/entrega. Não há cobrança. A equipe confirma o pedido e o estoque só é baixado na conclusão.

O token não aceita seleção livre de tenant em headers ou parâmetros. Em cada requisição, a API verifica novamente usuário, membership, status do tenant e papel atual no banco. Quando o vínculo é revogado ou o tenant suspenso, o token deixa de autorizar acesso.

Todos os recursos operacionais são consultados no escopo do tenant autenticado, reforçado por chaves estrangeiras compostas no banco. Produtos em grade são cadastrados como uma linha por combinação de atributos, com SKU, preço e estoque independentes. O pedido guarda preço e total do momento da cotação. O estoque só é baixado ao concluir um pedido, com linhas de movimentação correspondentes na mesma transação; falta de saldo rejeita a conclusão sem alterações parciais. Receber uma compra adiciona o saldo e cria conta a pagar na mesma operação. A auditoria registra logins bem-sucedidos e chamadas autenticadas, sem registrar senhas ou tokens.

Esta versão não integra gateway de pagamento, emissão fiscal, conciliação bancária, fechamento de caixa nem emissão de nota fiscal; não use os lançamentos como substituto de contabilidade ou transação bancária. A geração promocional é local e baseada em regras; a entrega pelo WhatsApp depende da configuração e aprovação da Meta descritas acima.

## Testes locais

```powershell
python -m pytest
```

Os testes usam SQLite temporário para validar autenticação, isolamento, catálogo, estoque, preços congelados e transições de pedidos. A migração PostgreSQL é a fonte de chaves estrangeiras e constraints no banco. RLS ainda não está habilitada nesta entrega.
