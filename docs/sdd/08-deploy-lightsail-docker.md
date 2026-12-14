# Deploy na AWS Lightsail por IP com Docker (HTTP)

Este procedimento publica a interface web, a API FastAPI e PostgreSQL na mesma instância Lightsail, usando Docker Compose e Caddy. Não exige domínio: o acesso é feito pelo IPv4 público ou estático da instância na porta 8080:

```text
http://IP_PUBLICO:8080
```

O Compose usa a porta 8080 do host para evitar conflito com serviços que já possam ocupar a porta 80. Ele usa `compose.lightsail.yaml` e não altera o Compose de desenvolvimento local.

## Limites e pré-requisitos

- Esta configuração usa HTTP sem TLS. Não use senhas ou dados reais até configurar um domínio e HTTPS.
- Para reduzir custos, é possível tentar um plano menor, mas 1 GB de RAM pode ficar limitado ao compilar e executar PostgreSQL, API e Next.js. Monitore memória e disco; se houver falta de memória ou containers instáveis, considere um plano com pelo menos 2 GB.
- Associe um IPv4 estático à instância para manter o endereço após parar e iniciar a máquina. Confira os custos e as condições do Lightsail.
- No firewall do Lightsail, permita TCP 22 somente a partir do IP do operador e TCP 8080 para os clientes que acessarão o site. Não abra 3000, 5432 ou 8000.
- O banco de dados deste piloto fica na mesma instância. Faça backups fora dela e teste restauração; o volume Docker não substitui backup.
- O Compose inclui o gerador e worker de campanhas semanais, mas este perfil HTTP não pode ativá-los: a Meta exige webhook HTTPS público e template promocional aprovado.
- Este guia prepara a implantação; não cria nem atualiza recursos na conta AWS.

## Instância atual

Conforme a captura do console Lightsail enviada em 14/12/2026, a instância existente tem esta configuração:

| Propriedade | Valor |
| --- | --- |
| Nome | `MariaVM` |
| Sistema operacional | Ubuntu |
| Região e zona | Ohio (`us-east-2`, zona A) |
| Plano | 1 GB RAM, 2 vCPUs, 40 GB SSD |
| Rede | Dual-stack; IPv4 estático associado |
| Estado da instância | Em execução |
| Verificações de status AWS | Aprovadas |

O plano atual tem 1 GB de RAM e pode ficar abaixo do necessário para compilar e manter todos os containers estáveis; acompanhe o uso de memória e considere aumentar o plano se houver reinicializações ou falta de memória. As verificações aprovadas indicam o estado da instância na AWS, não confirmam que a aplicação Lisa esteja implantada ou saudável.

Consulte o IPv4 estático atual diretamente no console Lightsail ao acessar `http://IP_PUBLICO:8080`. Não registre endereços públicos ou privados da instância neste repositório, especialmente se ele for público. O IPv4 privado só é válido na rede da AWS.

## Preparar a instância

Para uma instância nova, crie uma máquina Ubuntu no Lightsail e associe um IPv4 estático. Na `MariaVM` existente, não crie outra instância nem altere o endereço; confirme as regras de firewall descritas acima. Conecte-se por SSH usando a chave privada no seu próprio computador. Não copie nem envie a chave, senhas ou tokens pelo chat.

Na instância, instale Docker Compose e Git:

```bash
sudo apt-get update
sudo apt-get install -y docker.io docker-compose-v2 git
sudo systemctl enable --now docker
docker --version
docker compose version
```

Em uma instalação nova, clone o repositório em um diretório de implantação vazio:

```bash
sudo install -d -o "$USER" -g "$USER" /opt/lisa
git clone https://github.com/maduartisa/projeto-Lisa.git /opt/lisa/app-lightsail
cd /opt/lisa/app-lightsail
```

Para um repositório privado, use um método de acesso Git autorizado sem gravar tokens na URL.
Se já houver um checkout em `/opt/lisa/app-lightsail`, não clone por cima; entre no diretório existente com `cd /opt/lisa/app-lightsail`.

## Configurar os segredos

Gere os segredos uma única vez na instância. A senha do PostgreSQL usa somente caracteres hexadecimais para ser segura na URL de conexão:

```bash
POSTGRES_PASSWORD="$(openssl rand -hex 32)"
JWT_SECRET_KEY="$(openssl rand -hex 48)"
umask 077
printf 'POSTGRES_PASSWORD=%s\nJWT_SECRET_KEY=%s\n' \
  "$POSTGRES_PASSWORD" "$JWT_SECRET_KEY" > .env.lightsail
unset POSTGRES_PASSWORD JWT_SECRET_KEY
chmod 600 .env.lightsail
```

O arquivo `.env.lightsail` é ignorado pelo Git e contém segredos. Não o publique, não o envie em logs e não gere novos segredos em uma instalação já em uso.

As variáveis de marketing são opcionais para este piloto HTTP. Só as configure depois de publicar HTTPS em um domínio com certificado válido. `MARKETING_ENCRYPTION_KEY` deve ser uma chave Fernet gerada com `Fernet.generate_key()` e permanecer estável; a mesma chave e os valores `WHATSAPP_META_APP_SECRET`, `WHATSAPP_WEBHOOK_VERIFY_TOKEN` e `PUBLIC_BASE_URL` devem ser fornecidos aos serviços `api` e `marketing-worker`. Nunca coloque token de acesso Meta neste arquivo: a administradora o cadastra no painel, onde fica criptografado por empresa.

## Validar e iniciar

Na raiz `/opt/lisa/app-lightsail`, valide a configuração e inicie os serviços:

```bash
sudo docker compose --env-file .env.lightsail -f compose.lightsail.yaml config --quiet
sudo docker compose --env-file .env.lightsail -f compose.lightsail.yaml up --build -d
sudo docker compose --env-file .env.lightsail -f compose.lightsail.yaml ps
```

A API executa `alembic upgrade head` antes de iniciar. PostgreSQL e API não publicam portas no host. Caddy recebe tráfego na porta 8080 do host, encaminha à interface web na rede Docker e serve HTTP sem certificado TLS.

Verifique a interface e a API na própria instância:

```bash
curl --fail --show-error http://127.0.0.1:8080/
curl --fail --show-error http://127.0.0.1:8080/health/ready
```

No navegador, acesse `http://IP_PUBLICO:8080`, substituindo `IP_PUBLICO` pelo IPv4 estático da instância. Use dados fictícios até que HTTPS, backups, restauração e controles operacionais tenham sido configurados e verificados.
A tela inicial de login exibe um QR code para abrir esse mesmo endereço no celular; ele também pode ser reaberto em **Acesso pelo celular** na Visão geral após entrar no painel. Gere o QR a partir de um endereço acessível pelo telefone; `localhost` só funciona no próprio computador.

## Operação

Ver estado e logs:

```bash
sudo docker compose --env-file .env.lightsail -f compose.lightsail.yaml ps
sudo docker compose --env-file .env.lightsail -f compose.lightsail.yaml logs --tail=100 api web caddy db marketing-worker
```

### Deploy automático a partir de `main`

O timer da instância pode verificar `origin/main` a cada dois minutos, sem abrir a porta SSH para GitHub Actions e sem guardar uma chave privada no GitHub. Em commits que alteram a aplicação, o script salva um dump local antes de atualizar, mescla somente fast-forward, valida o Compose, compila os serviços em sequência, inicia-os e verifica API, interface e worker. Commits apenas de documentação sincronizam o checkout sem reconstruir os containers.

Depois de atualizar o checkout para incluir os arquivos do timer, instale e habilite o serviço uma única vez:

```bash
cd /opt/lisa/app-lightsail
sudo install -m 0644 deploy/lightsail/lisa-auto-deploy.service /etc/systemd/system/lisa-auto-deploy.service
sudo install -m 0644 deploy/lightsail/lisa-auto-deploy.timer /etc/systemd/system/lisa-auto-deploy.timer
sudo install -d -o root -g root -m 0700 /var/lib/lisa-auto-deploy /var/backups/lisa
git rev-parse HEAD | sudo tee /var/lib/lisa-auto-deploy/last-successful-commit >/dev/null
sudo chmod 600 /var/lib/lisa-auto-deploy/last-successful-commit
sudo systemctl daemon-reload
sudo systemctl enable --now lisa-auto-deploy.timer
sudo systemctl start lisa-auto-deploy.service
```

Confira o timer e o histórico de execução:

```bash
sudo systemctl list-timers lisa-auto-deploy.timer --no-pager
sudo journalctl -u lisa-auto-deploy.service -n 100 --no-pager
```

O script guarda os sete dumps pré-deploy mais recentes em `/var/backups/lisa` e remove os mais antigos. Eles estão no mesmo disco da instância e não protegem contra perda da máquina; copie backups importantes para armazenamento externo e teste a restauração. Se um deploy falhar, o commit fica marcado para não repetir a cada dois minutos. Corrija a causa e tente novamente com:

```bash
sudo rm -f /var/lib/lisa-auto-deploy/failed-commit
sudo systemctl start lisa-auto-deploy.service
```

O timer executa código versionado em `main` com permissões de root para construir e atualizar containers. Restrinja quem pode enviar alterações para `main`. Monitore espaço em disco, memória, logs, custos e a validade dos backups.

Sem o timer instalado, atualize manualmente: faça backup do PostgreSQL, execute `git pull --ff-only` e siga a seção **Validar e iniciar**. Não force o pull se houver alterações locais em Compose/Caddyfile; preserve e reconcilie-as sem substituir `.env.lightsail`.

```bash
cd /opt/lisa/app-lightsail
umask 077
sudo docker compose --env-file .env.lightsail -f compose.lightsail.yaml exec -T db \
  pg_dump -U lisa_app -d platform -Fc > "$HOME/lisa-$(date +%F-%H%M%S).dump"
git pull --ff-only origin main
sudo docker compose --env-file .env.lightsail -f compose.lightsail.yaml config --quiet
sudo docker compose --env-file .env.lightsail -f compose.lightsail.yaml up --build -d
```

## Campanhas semanais pelo WhatsApp

Para ativar campanhas, primeiro configure domínio e HTTPS válido no Caddyfile e atualize o firewall para permitir HTTPS. Em seguida, cadastre o callback `https://SEU_HOST/api/v1/webhooks/whatsapp` na Meta, configure o segredo do app e token de verificação e aprove um template de categoria marketing com as cinco variáveis documentadas em `application/README.md`. A administradora configura a conta de cada empresa no painel, revisa a prévia e aprova o envio às quartas-feiras às 10h (Brasília). O worker só envia a contatos com consentimento explícito; `SAIR`/`PARAR` revoga o consentimento. Sem HTTPS, conta Meta e template aprovado, mantenha a automação desativada. Nunca coloque tokens no repositório nem neste chat.
