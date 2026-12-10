"use client";

import { MessageCircle, Send, Smartphone } from "lucide-react";
import { useEffect, useMemo, useState, type FormEvent } from "react";

import { formatCurrency, formatDate, statusLabels } from "@/lib/format";
import type { Customer, Order, Product } from "@/lib/types";
import { Button, Field, SelectField } from "@/components/ui";
import { api } from "@/lib/api";

type Props = {
  customers: Customer[];
  orders: Order[];
  products: Product[];
  tenantSlug: string;
  token: string;
  canManageCampaigns: boolean;
};

type MarketingSettings = {
  configured: boolean;
  active: boolean;
  meta_phone_number_id: string | null;
  meta_template_name: string | null;
  meta_template_language: string | null;
  weekday: number;
  send_hour: number;
  next_run_at: string | null;
  last_run_at: string | null;
  opted_in_customer_count: number;
};

type MarketingPreview = {
  product_name: string;
  product_category: string;
  product_price: string;
  eligible_customer_count: number;
  scheduled_for: string;
  message_preview: string;
};

type MarketingCampaign = {
  id: string;
  product_name: string;
  product_category: string;
  product_price: string;
  status: string;
  recipient_count: number;
  sent_count: number;
  failed_count: number;
  scheduled_for: string;
  completed_at: string | null;
  created_at: string;
};

const campaignStatusLabels: Record<string, string> = {
  sending: "Em envio",
  sent: "Concluída",
  partial: "Parcial",
  failed: "Falhou",
  no_recipients: "Sem destinatários",
};

function whatsappUrl(phone: string, message: string) {
  let number = phone.replace(/\D/g, "");
  if (number.length === 10 || number.length === 11) number = `55${number}`;
  if (number.length < 12 || number.length > 15) return null;
  return `https://wa.me/${number}?text=${encodeURIComponent(message)}`;
}

export function WhatsAppModule({
  customers,
  orders,
  products,
  tenantSlug,
  token,
  canManageCampaigns,
}: Props) {
  const [customerId, setCustomerId] = useState("");
  const [template, setTemplate] = useState("welcome");
  const [customMessage, setCustomMessage] = useState("");
  const customer = customers.find((item) => item.id === customerId);
  const latestOrder = useMemo(
    () => orders.find((order) => order.customer_id === customerId),
    [customerId, orders],
  );
  const latestOrderProduct = latestOrder?.items
    .map((item) => products.find((product) => product.id === item.product_id)?.name)
    .filter(Boolean)
    .join(", ");

  const message = customMessage.trim() || (() => {
    if (!customer) return "";
    if (template === "order") {
      if (!latestOrder) return `Olá, ${customer.name}! Não encontramos um pedido recente associado ao seu cadastro. Se precisar, estamos à disposição.`;
      return `Olá, ${customer.name}! Atualização do seu pedido #${latestOrder.id.slice(0, 8).toUpperCase()}. Status: ${statusLabels[latestOrder.status]}. Itens: ${latestOrderProduct || "em separação"}. Total: ${formatCurrency(latestOrder.total)}.`;
    }
    if (template === "catalog") {
      const origin = typeof window === "undefined" ? "" : window.location.origin;
      return `Olá, ${customer.name}! Confira nosso catálogo online: ${origin}/catalog/${tenantSlug}`;
    }
    if (template === "custom") return "";
    return `Olá, ${customer.name}! Aqui é da equipe comercial. Como podemos ajudar você hoje?`;
  })();
  const url = customer?.phone ? whatsappUrl(customer.phone, message) : null;
  const [marketingSettings, setMarketingSettings] = useState<MarketingSettings | null>(null);
  const [marketingPreview, setMarketingPreview] = useState<MarketingPreview | null>(null);
  const [campaigns, setCampaigns] = useState<MarketingCampaign[]>([]);
  const [phoneNumberId, setPhoneNumberId] = useState("");
  const [accessToken, setAccessToken] = useState("");
  const [templateName, setTemplateName] = useState("weekly_catalog_promo");
  const [marketingBusy, setMarketingBusy] = useState(false);
  const [marketingError, setMarketingError] = useState("");
  const [previewError, setPreviewError] = useState("");

  async function refreshMarketing() {
    if (!canManageCampaigns) return;
    const [settings, history] = await Promise.all([
      api<MarketingSettings>("/api/v1/admin/marketing/settings", token),
      api<MarketingCampaign[]>("/api/v1/admin/marketing/campaigns", token),
    ]);
    setMarketingSettings(settings);
    setPhoneNumberId(settings.meta_phone_number_id || "");
    setTemplateName(settings.meta_template_name || "weekly_catalog_promo");
    setCampaigns(history);
    try {
      setMarketingPreview(
        await api<MarketingPreview>("/api/v1/admin/marketing/preview", token),
      );
      setPreviewError("");
    } catch (issue) {
      setMarketingPreview(null);
      setPreviewError(issue instanceof Error ? issue.message : "Não foi possível gerar a sugestão.");
    }
  }

  useEffect(() => {
    if (!canManageCampaigns) return;
    let active = true;
    async function load() {
      try {
        await refreshMarketing();
      } catch (issue) {
        if (active) {
          setMarketingError(issue instanceof Error ? issue.message : "Não foi possível carregar as campanhas.");
        }
      }
    }
    void load();
    return () => { active = false; };
  }, [canManageCampaigns, token]);

  async function saveMarketingSettings(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setMarketingError("");
    setMarketingBusy(true);
    try {
      const settings = await api<MarketingSettings>(
        "/api/v1/admin/marketing/settings",
        token,
        {
          method: "POST",
          body: JSON.stringify({
            meta_phone_number_id: phoneNumberId.trim(),
            meta_access_token: accessToken.trim() || null,
            meta_template_name: templateName.trim(),
            meta_template_language: "pt_BR",
          }),
        },
      );
      setMarketingSettings(settings);
      setAccessToken("");
      await refreshMarketing();
    } catch (issue) {
      setMarketingError(issue instanceof Error ? issue.message : "Não foi possível salvar as credenciais.");
    } finally {
      setMarketingBusy(false);
    }
  }

  async function setMarketingActive(active: boolean) {
    setMarketingError("");
    setMarketingBusy(true);
    try {
      const settings = await api<MarketingSettings>(
        "/api/v1/admin/marketing/automation",
        token,
        { method: "POST", body: JSON.stringify({ active }) },
      );
      setMarketingSettings(settings);
      await refreshMarketing();
    } catch (issue) {
      setMarketingError(issue instanceof Error ? issue.message : "Não foi possível atualizar o agendamento.");
    } finally {
      setMarketingBusy(false);
    }
  }

  return (
    <div className="page-content">
      <section className="page-title-row">
        <div>
          <p className="eyebrow">ATENDIMENTO E RELACIONAMENTO</p>
          <h1>WhatsApp</h1>
          <p className="page-lead">Abra conversas com mensagens prontas, atualizações de pedido e link do catálogo.</p>
        </div>
      </section>

      <div className="whatsapp-layout">
        <section className="surface-card whatsapp-card">
          <div className="whatsapp-card-heading">
            <span className="whatsapp-icon"><MessageCircle size={20} /></span>
            <div><h2>Iniciar conversa</h2><p>A mensagem abre no WhatsApp para você revisar e enviar.</p></div>
          </div>
          <div className="form-grid form-grid-single">
            <SelectField label="Cliente" onChange={(event) => {
              setCustomerId(event.target.value);
              setCustomMessage("");
            }} value={customerId}>
              <option value="">Selecione um cliente</option>
              {customers.map((item) => <option key={item.id} value={item.id}>{item.name}{item.phone ? ` · ${item.phone}` : " · sem telefone"}</option>)}
            </SelectField>
            {customer ? <div className="whatsapp-contact">
              <span className="customer-avatar">{customer.name.charAt(0).toUpperCase()}</span>
              <span><strong>{customer.name}</strong><small>{customer.phone || "Cadastre um telefone para abrir a conversa"}</small></span>
            </div> : null}
            <SelectField label="Modelo de mensagem" onChange={(event) => {
              setTemplate(event.target.value);
              setCustomMessage("");
            }} value={template}>
              <option value="welcome">Atendimento geral</option>
              <option value="order">Atualização do pedido mais recente</option>
              <option value="catalog">Enviar link do catálogo</option>
              <option value="custom">Escrever mensagem personalizada</option>
            </SelectField>
            {template === "custom" || customMessage ? (
              <label className="field">
                <span>Mensagem</span>
                <textarea maxLength={1200} onChange={(event) => setCustomMessage(event.target.value)} placeholder="Escreva sua mensagem..." rows={5} value={customMessage} />
              </label>
            ) : <div className="whatsapp-preview"><span>PRÉVIA DA MENSAGEM</span><p>{message || "Selecione um cliente para visualizar a mensagem."}</p></div>}
            {customer?.phone && url && message ? (
              <a className="button button-primary whatsapp-send" href={url} rel="noreferrer" target="_blank">
                <Send size={16} /> Abrir conversa no WhatsApp
              </a>
            ) : <p className="whatsapp-hint"><Smartphone size={15} />{!customer?.phone || !url ? "Selecione um cliente com telefone cadastrado em formato válido para o WhatsApp." : "Escreva sua mensagem para habilitar o WhatsApp."}</p>}
          </div>
          <p className="checkout-disclaimer">Esta ação manual abre o link oficial wa.me para revisão e não registra entrega. Campanhas semanais são uma função separada, enviada pela API Meta somente após configuração, consentimento e aprovação.</p>
        </section>

        <section className="surface-card whatsapp-guide">
          <span className="eyebrow">O QUE JÁ FUNCIONA</span>
          <h2>Atendimento conectado à operação</h2>
          <ul>
            <li>Conversa direta com clientes cadastrados.</li>
            <li>Texto personalizado antes de abrir o aplicativo.</li>
            <li>Atalho com o status e o total do pedido mais recente.</li>
            <li>Compartilhamento do catálogo digital.</li>
          </ul>
          <div className="whatsapp-latest">
            <strong>Pedidos recentes</strong>
            {orders.slice(0, 4).map((order) => {
              const orderCustomer = customers.find((item) => item.id === order.customer_id);
              return <div key={order.id}><span>{orderCustomer?.name || "Cliente"}<small> · {formatDate(order.created_at)}</small></span><b>{formatCurrency(order.total)}</b></div>;
            })}
            {!orders.length ? <small>Nenhum pedido cadastrado ainda.</small> : null}
          </div>
          <Button onClick={() => setTemplate("order")} variant="secondary">Preparar atualização de pedido</Button>
        </section>
        {canManageCampaigns ? (
          <section className="surface-card whatsapp-card whatsapp-campaign-card">
            <div className="whatsapp-card-heading">
              <span className="whatsapp-icon"><MessageCircle size={20} /></span>
              <div><h2>Campanhas preditivas semanais</h2><p>Recomenda produtos com estoque a partir das vendas concluídas dos últimos 90 dias.</p></div>
            </div>
            <p className="whatsapp-hint">O gerador funciona localmente, sem enviar dados de clientes a uma IA externa. O disparo usa a conta WhatsApp Business da própria empresa.</p>
            {marketingSettings ? (
              <div className="whatsapp-preview">
                <span>STATUS DA AUTOMAÇÃO</span>
                <p>{marketingSettings.active
                  ? `Ativa · próxima campanha: ${marketingSettings.next_run_at ? new Date(marketingSettings.next_run_at).toLocaleString("pt-BR", { timeZone: "America/Sao_Paulo" }) : "agendamento pendente"}`
                  : marketingSettings.configured ? "Configurada, aguardando aprovação para ativar." : "Configure a conta Meta da empresa para habilitar o envio."}
                  <br />{marketingSettings.opted_in_customer_count} cliente(s) com consentimento e telefone válido.
                </p>
              </div>
            ) : null}
            <form className="form-grid form-grid-single" onSubmit={saveMarketingSettings}>
              <Field autoComplete="off" label="ID do número WhatsApp (Meta)" maxLength={32} onChange={(event) => setPhoneNumberId(event.target.value)} required value={phoneNumberId} />
              <Field autoComplete="new-password" label="Token de acesso Meta (armazenado criptografado)" onChange={(event) => setAccessToken(event.target.value)} placeholder={marketingSettings?.configured ? "Deixe vazio para manter o token atual" : "Token de acesso da conta Meta"} required={!marketingSettings?.configured} type="password" value={accessToken} />
              <Field autoComplete="off" label="Nome do template promocional aprovado" maxLength={128} onChange={(event) => setTemplateName(event.target.value)} required value={templateName} />
              <p className="checkout-disclaimer">O template aprovado deve usar 5 variáveis no corpo, nesta ordem: nome, produto, preço, categoria e link do catálogo; inclua “Responda SAIR para cancelar”. O token nunca é exibido novamente.</p>
              <Button loading={marketingBusy} type="submit" variant="secondary">Salvar conta Meta</Button>
            </form>
            {marketingPreview ? (
              <div className="whatsapp-preview">
                <span>SUGESTÃO PARA A PRÓXIMA QUARTA-FEIRA, ÀS 10H (BRASÍLIA)</span>
                <p>{marketingPreview.message_preview}</p>
                <small>{marketingPreview.eligible_customer_count} destinatário(s) autorizados · recomendação: {marketingPreview.product_name}</small>
              </div>
            ) : <p className="whatsapp-hint">{previewError || "Carregando sugestão de produtos..."}</p>}
            <div className="table-actions">
              {marketingSettings?.active ? (
                <Button disabled={marketingBusy} onClick={() => void setMarketingActive(false)} variant="secondary">Pausar envios semanais</Button>
              ) : (
                <Button
                  disabled={marketingBusy || !marketingSettings?.configured || !marketingPreview || !marketingPreview.eligible_customer_count}
                  onClick={() => {
                    if (window.confirm("Aprovar o conteúdo e ativar o envio semanal para clientes com consentimento?")) {
                      void setMarketingActive(true);
                    }
                  }}
                >Aprovar e ativar envios</Button>
              )}
            </div>
            <p className="checkout-disclaimer">O envio só inicia após aprovação, configuração das variáveis secretas e template Meta aprovado. Clientes podem cancelar a qualquer momento respondendo SAIR.</p>
            {marketingError ? <p className="form-error" role="alert">{marketingError}</p> : null}
            <div className="whatsapp-latest">
              <strong>Histórico de campanhas</strong>
              {campaigns.map((campaign) => (
                <div key={campaign.id}>
                  <span>{campaign.product_name} · {formatDate(campaign.created_at)}<small> · {campaignStatusLabels[campaign.status] || campaign.status}</small></span>
                  <b>{campaign.sent_count}/{campaign.recipient_count} · {campaign.failed_count} falhas</b>
                </div>
              ))}
              {!campaigns.length ? <small>Nenhuma campanha enviada ainda.</small> : null}
            </div>
          </section>
        ) : null}
      </div>
    </div>
  );
}
