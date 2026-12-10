# projeto-Lisa
# Lisa Comercial

Documentação do projeto:

- [Fase 1 — Especificação de requisitos](docs/sdd/01-especificacao-requisitos.md)
- [Fase 2 — Arquitetura e instalação](docs/sdd/02-arquitetura-e-instalacao.md)
- [Fase 3 — Especificação técnica e plano](docs/sdd/03-especificacao-tecnica-e-plano.md)
- [Fase 4 — Manual de instalação, operação e validação](docs/sdd/04-manual-instalacao-operacao-validacao.md)
- [Fase 5 — Guia de infraestrutura AWS CDK](docs/sdd/05-guia-infraestrutura-cdk-implantacao.md)
- [Fase 6 — Implementação local da infraestrutura CDK](docs/sdd/06-implementacao-infraestrutura-cdk.md)
- [Deploy AWS de baixo custo — sem Docker](docs/sdd/07-deploy-aws-baixo-custo.md)
- [Deploy do site na AWS Lightsail por IP com Docker (HTTP)](docs/sdd/08-deploy-lightsail-docker.md)

O projeto CDK em [`infrastructure/`](infrastructure/README.md) contém a infraestrutura-base para AWS; não foi implantado. A implantação da aplicação em Lightsail usa o Compose em [`compose.lightsail.yaml`](compose.lightsail.yaml), separado do ambiente local.

A aplicação em [`application/`](application/README.md) inclui uma interface web responsiva para catálogo e operação comercial, com autenticação multiempresa, clientes, equipe e perfis, produtos com variações de tamanho/cor e SKU próprio, compras, estoque, pedidos online sem cobrança, PDV operacional, financeiro básico, auditoria de acessos e campanhas semanais preditivas no WhatsApp sob consentimento e aprovação da administradora. Gateways de pagamento, emissão fiscal e chatbot continuam como fases futuras.

## Executar localmente no Windows

Com o Docker Desktop instalado e em execução, abra [`iniciar-local.bat`](iniciar-local.bat) e escolha **Iniciar aplicacao**. O script inicia API, interface e banco de dados; quando terminar, acesse `http://localhost:3000`. Escolha **Parar aplicacao** para parar os serviços sem apagar os dados. A opção **Ver estado** mostra os serviços do Compose.
