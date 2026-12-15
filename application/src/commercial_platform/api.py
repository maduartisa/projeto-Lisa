from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import hmac
import json
import re
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

import jwt
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from commercial_platform.config import Settings
from commercial_platform.database import session_dependency
from commercial_platform.models import (
    AccessLog,
    Customer,
    FinancialEntry,
    FulfillmentMethod,
    InventoryMovement,
    InventoryMovementType,
    MarketingAutomation,
    MarketingCampaign,
    MembershipRole,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    Purchase,
    PurchaseItem,
    Product,
    Supplier,
    Tenant,
    TenantMembership,
    TenantStatus,
    User,
)
from commercial_platform.nfe import MAX_NFE_ITEMS, NfeItem, parse_nfe
from commercial_platform.schemas import (
    AccessLogResponse,
    CurrentUserResponse,
    CustomerCreate,
    CustomerMarketingConsent,
    CustomerResponse,
    EmployeeCreate,
    EmployeeResponse,
    EmployeeUpdate,
    FinancialEntryCreate,
    FinancialEntryResponse,
    InventoryAdjustment,
    InventoryMovementResponse,
    LoginRequest,
    MarketingAutomationActivation,
    MarketingCampaignResponse,
    MarketingPreviewResponse,
    MarketingSettingsResponse,
    MarketingSettingsUpsert,
    OrderCreate,
    OrderResponse,
    OrderStatusUpdate,
    PublicOrderCreate,
    PublicOrderReceipt,
    PurchaseCreate,
    PurchaseImportRequest,
    PurchaseImportResponse,
    PurchaseResponse,
    PurchaseStatusUpdate,
    ProductCreate,
    ProductResponse,
    ProductUpdate,
    PublicProductResponse,
    PublicTenantResponse,
    SupplierCreate,
    SupplierResponse,
    TenantSlug,
    TenantRegistrationRequest,
    TokenResponse,
)
from commercial_platform.security import (
    DUMMY_PASSWORD_HASH,
    decode_access_token,
    issue_access_token,
    membership_is_active,
    hash_password,
    token_ids,
    verify_password,
)
from commercial_platform.marketing import (
    eligible_customers,
    encrypt_access_token,
    next_campaign_run,
    normalize_whatsapp_phone,
    recommend_product,
)

bearer_scheme = HTTPBearer(auto_error=False)
CENT = Decimal("0.01")
MAX_ORDER_TOTAL = Decimal("999999999999.99")
ORDER_TRANSITIONS = {
    OrderStatus.QUOTE: {OrderStatus.PENDING, OrderStatus.CANCELLED},
    OrderStatus.PENDING: {OrderStatus.SEPARATING, OrderStatus.CANCELLED},
    OrderStatus.SEPARATING: {
        OrderStatus.READY_FOR_PICKUP,
        OrderStatus.IN_TRANSIT,
        OrderStatus.COMPLETED,
        OrderStatus.CANCELLED,
    },
    OrderStatus.READY_FOR_PICKUP: {OrderStatus.COMPLETED, OrderStatus.CANCELLED},
    OrderStatus.IN_TRANSIT: {OrderStatus.COMPLETED, OrderStatus.CANCELLED},
    OrderStatus.COMPLETED: set(),
    OrderStatus.CANCELLED: set(),
}


@dataclass(frozen=True)
class AuthContext:
    user: User
    tenant: Tenant
    membership: TenantMembership


def create_app(settings: Settings, session_factory: sessionmaker[Session]) -> FastAPI:
    app = FastAPI(title="Commercial Platform API", version="0.1.0")
    app.state.session_factory = session_factory
    app.state.settings = settings
    get_session = session_dependency(session_factory)
    router = APIRouter(prefix="/api/v1")

    def current_context(
        request: Request,
        credentials: Annotated[
            HTTPAuthorizationCredentials | None,
            Depends(bearer_scheme),
        ],
        session: Annotated[Session, Depends(get_session)],
    ) -> AuthContext:
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Autenticação obrigatória.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        try:
            claims = decode_access_token(credentials.credentials, settings)
            user_id, tenant_id, membership_id = token_ids(claims)
        except (jwt.InvalidTokenError, KeyError, TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token inválido ou expirado.",
                headers={"WWW-Authenticate": "Bearer"},
            ) from None

        membership = session.scalar(
            select(TenantMembership)
            .where(
                TenantMembership.id == membership_id,
                TenantMembership.user_id == user_id,
                TenantMembership.tenant_id == tenant_id,
            )
        )
        if membership is None or not membership_is_active(membership):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Vínculo inativo ou acesso à empresa indisponível.",
            )
        if claims.get("role") != membership.role:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token inválido ou expirado.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        session.add(
            AccessLog(
                tenant_id=membership.tenant_id,
                user_id=membership.user_id,
                action=f"{request.method} {request.url.path}",
            )
        )
        session.commit()
        return AuthContext(
            user=membership.user,
            tenant=membership.tenant,
            membership=membership,
        )

    def require_role(context: AuthContext, *roles: MembershipRole) -> None:
        if context.membership.role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Permissão insuficiente para esta operação.",
            )

    def is_duplicate_sku_error(error: IntegrityError) -> bool:
        original_error = error.orig
        constraint_name = getattr(getattr(original_error, "diag", None), "constraint_name", None)
        if constraint_name == "uq_products_tenant_sku":
            return True
        return "products.tenant_id, products.sku" in str(original_error)

    def is_duplicate_tenant_registration_error(error: IntegrityError) -> bool:
        original_error = error.orig
        constraint_name = getattr(getattr(original_error, "diag", None), "constraint_name", None)
        if constraint_name in {"tenants_slug_key", "users_email_key"}:
            return True
        return (
            "UNIQUE constraint failed: tenants.slug" in str(original_error)
            or "UNIQUE constraint failed: users.email" in str(original_error)
        )

    def get_tenant_product(
        session: Session, tenant_id: UUID, product_id: UUID, *, lock: bool = False
    ) -> Product:
        query = select(Product).where(
            Product.id == product_id, Product.tenant_id == tenant_id
        )
        if lock:
            query = query.with_for_update()
        product = session.scalar(query)
        if product is None:
            raise HTTPException(status_code=404, detail="Produto não encontrado.")
        return product

    def get_tenant_order(
        session: Session, tenant_id: UUID, order_id: UUID, *, lock: bool = False
    ) -> Order:
        query = (
            select(Order)
            .where(Order.id == order_id, Order.tenant_id == tenant_id)
        )
        if lock:
            query = query.with_for_update()
        order = session.scalar(query)
        if order is None:
            raise HTTPException(status_code=404, detail="Pedido não encontrado.")
        return order

    @app.get("/health/live")
    def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready(session: Annotated[Session, Depends(get_session)]) -> dict[str, str]:
        session.execute(select(1))
        return {"status": "ok"}

    @router.post("/auth/token", response_model=TokenResponse)
    def login(
        payload: LoginRequest,
        session: Annotated[Session, Depends(get_session)],
    ) -> TokenResponse:
        user = session.scalar(
            select(User).where(User.email == payload.email.lower())
        )
        membership = None
        if user is not None:
            membership = session.scalar(
                select(TenantMembership)
                .join(Tenant)
                .where(
                    TenantMembership.user_id == user.id,
                    Tenant.slug == payload.tenant_slug,
                )
            )
        password_hash = (
            user.password_hash if user is not None else DUMMY_PASSWORD_HASH
        )
        password_valid = verify_password(payload.password, password_hash)
        if (
            user is None
            or membership is None
            or not membership_is_active(membership)
            or not password_valid
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Credenciais inválidas.",
            )
        session.add(
            AccessLog(
                tenant_id=membership.tenant_id,
                user_id=user.id,
                action="POST /api/v1/auth/token (login)",
            )
        )
        session.commit()
        token, lifetime = issue_access_token(user, membership, settings)
        return TokenResponse(access_token=token, expires_in=lifetime)

    @router.post(
        "/auth/register",
        response_model=TokenResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def register_tenant(
        payload: TenantRegistrationRequest,
        session: Annotated[Session, Depends(get_session)],
    ) -> TokenResponse:
        if session.scalar(select(Tenant.id).where(Tenant.slug == payload.tenant_slug)):
            raise HTTPException(
                status_code=409,
                detail="O identificador da empresa já está em uso.",
            )
        email = str(payload.email).lower()
        if session.scalar(select(User.id).where(User.email == email)):
            raise HTTPException(
                status_code=409,
                detail="Este e-mail já possui acesso ao sistema.",
            )

        tenant = Tenant(
            slug=payload.tenant_slug,
            display_name=payload.company_name,
            status=TenantStatus.ACTIVE,
        )
        user = User(
            email=email,
            password_hash=hash_password(payload.password),
            is_active=True,
        )
        try:
            session.add_all((tenant, user))
            session.flush()
            membership = TenantMembership(
                tenant_id=tenant.id,
                user_id=user.id,
                display_name=payload.admin_name,
                role=MembershipRole.COMPANY_ADMIN,
                is_active=True,
            )
            session.add(membership)
            session.commit()
        except IntegrityError as error:
            session.rollback()
            if is_duplicate_tenant_registration_error(error):
                raise HTTPException(
                    status_code=409,
                    detail="O identificador da empresa ou o e-mail já está em uso.",
                ) from None
            raise

        token, lifetime = issue_access_token(user, membership, settings)
        return TokenResponse(access_token=token, expires_in=lifetime)

    @router.get("/auth/me", response_model=CurrentUserResponse)
    def me(context: Annotated[AuthContext, Depends(current_context)]) -> dict:
        return {
            "user": context.user,
            "tenant": {
                "id": context.tenant.id,
                "slug": context.tenant.slug,
                "display_name": context.tenant.display_name,
                "status": context.tenant.status,
                "role": context.membership.role,
                "created_at": context.tenant.created_at,
            },
        }

    @router.get("/admin/tenants/me", response_model=CurrentUserResponse)
    def tenant_context(
        context: Annotated[AuthContext, Depends(current_context)],
    ) -> dict:
        return {
            "user": context.user,
            "tenant": {
                "id": context.tenant.id,
                "slug": context.tenant.slug,
                "display_name": context.tenant.display_name,
                "status": context.tenant.status,
                "role": context.membership.role,
                "created_at": context.tenant.created_at,
            },
        }

    @router.get(
        "/public/{tenant_slug}",
        response_model=PublicTenantResponse,
    )
    def public_tenant(
        tenant_slug: TenantSlug,
        session: Annotated[Session, Depends(get_session)],
    ) -> Tenant:
        tenant = session.scalar(
            select(Tenant).where(
                Tenant.slug == tenant_slug,
                Tenant.status == TenantStatus.ACTIVE,
            )
        )
        if tenant is None:
            raise HTTPException(status_code=404, detail="Catálogo não encontrado.")
        return tenant

    @router.get(
        "/public/{tenant_slug}/catalog",
        response_model=list[PublicProductResponse],
    )
    def public_catalog(
        tenant_slug: TenantSlug,
        session: Annotated[Session, Depends(get_session)],
        q: str | None = Query(default=None, max_length=160),
        category: str | None = Query(default=None, max_length=100),
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ) -> list[dict]:
        tenant = session.scalar(
            select(Tenant).where(
                Tenant.slug == tenant_slug,
                Tenant.status == TenantStatus.ACTIVE,
            )
        )
        if tenant is None:
            raise HTTPException(status_code=404, detail="Catálogo não encontrado.")
        query = select(Product).where(
            Product.tenant_id == tenant.id,
            Product.is_active.is_(True),
        )
        if q:
            query = query.where(
                Product.name.ilike(f"%{q}%") | Product.sku.ilike(f"%{q}%")
            )
        if category:
            query = query.where(Product.category == category)
        products = session.scalars(
            query.order_by(Product.name, Product.id).limit(limit).offset(offset)
        ).all()
        return [
            {
                "id": product.id,
                "sku": product.sku,
                "name": product.name,
                "category": product.category,
                "size": product.size,
                "color": product.color,
                "description": product.description,
                "price": product.price,
                "in_stock": product.stock_quantity > 0,
                "image_url": product.image_url,
            }
            for product in products
        ]

    @router.post(
        "/public/{tenant_slug}/orders",
        response_model=PublicOrderReceipt,
        status_code=status.HTTP_201_CREATED,
    )
    def create_public_order(
        tenant_slug: TenantSlug,
        payload: PublicOrderCreate,
        session: Annotated[Session, Depends(get_session)],
    ) -> dict:
        tenant = session.scalar(
            select(Tenant).where(
                Tenant.slug == tenant_slug,
                Tenant.status == TenantStatus.ACTIVE,
            )
        )
        if tenant is None:
            raise HTTPException(status_code=404, detail="Catálogo não encontrado.")
        if payload.marketing_opt_in and normalize_whatsapp_phone(payload.phone or "") is None:
            raise HTTPException(
                status_code=422,
                detail="Informe um telefone válido para autorizar novidades pelo WhatsApp.",
            )
        requested = sorted(payload.items, key=lambda item: item.product_id)
        products = list(
            session.scalars(
                select(Product)
                .where(
                    Product.tenant_id == tenant.id,
                    Product.id.in_([item.product_id for item in requested]),
                    Product.is_active.is_(True),
                )
                .order_by(Product.id)
                .with_for_update()
            ).all()
        )
        if len(products) != len(requested):
            raise HTTPException(
                status_code=422,
                detail="Um ou mais produtos não existem ou estão indisponíveis.",
            )
        product_by_id = {product.id: product for product in products}
        total = Decimal("0.00")
        order_items = []
        for requested_item in requested:
            product = product_by_id[requested_item.product_id]
            if product.stock_quantity < requested_item.quantity:
                raise HTTPException(
                    status_code=409,
                    detail=f"Estoque insuficiente para o produto {product.sku}.",
                )
            line_total = (product.price * requested_item.quantity).quantize(
                CENT, rounding=ROUND_HALF_UP
            )
            total += line_total
            if total > MAX_ORDER_TOTAL:
                raise HTTPException(
                    status_code=422,
                    detail="O total do pedido excede o limite suportado.",
                )
            order_items.append(
                OrderItem(
                    tenant_id=tenant.id,
                    product_id=product.id,
                    quantity=requested_item.quantity,
                    unit_price=product.price,
                    line_total=line_total,
                )
            )
        customer = Customer(
            tenant_id=tenant.id,
            name=payload.customer_name,
            phone=payload.phone,
            email=str(payload.email).lower() if payload.email else None,
            marketing_opt_in=payload.marketing_opt_in,
            marketing_opt_in_at=(
                datetime.now(timezone.utc) if payload.marketing_opt_in else None
            ),
        )
        session.add(customer)
        session.flush()
        order = Order(
            tenant_id=tenant.id,
            customer_id=customer.id,
            status=OrderStatus.PENDING,
            source=OrderSource.CATALOG,
            fulfillment_method=payload.fulfillment_method,
            total=total,
            items=order_items,
        )
        session.add(order)
        session.commit()
        return {"order_id": order.id, "status": order.status, "total": order.total}

    @router.get("/admin/products", response_model=list[ProductResponse])
    def list_products(
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
        q: str | None = Query(default=None, max_length=160),
        category: str | None = Query(default=None, max_length=100),
        limit: int = Query(default=100, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> list[dict]:
        require_role(
            context,
            MembershipRole.COMPANY_ADMIN,
            MembershipRole.INVENTORY_MANAGER,
            MembershipRole.COUNTER_OPERATOR,
        )
        query = select(Product).where(Product.tenant_id == context.tenant.id)
        if q:
            query = query.where(
                Product.name.ilike(f"%{q}%") | Product.sku.ilike(f"%{q}%")
            )
        if category:
            query = query.where(Product.category == category)
        products = list(
            session.scalars(
                query.order_by(Product.name, Product.id).limit(limit).offset(offset)
            ).all()
        )
        include_cost = context.membership.role in {
            MembershipRole.COMPANY_ADMIN,
            MembershipRole.INVENTORY_MANAGER,
        }
        return [
            {
                **ProductResponse.model_validate(product).model_dump(),
                **(
                    {}
                    if include_cost
                    else {
                        "cost_price": None,
                        "icms_rate": None,
                        "ipi_rate": None,
                        "pis_rate": None,
                        "cofins_rate": None,
                    }
                ),
            }
            for product in products
        ]

    @router.post(
        "/admin/products",
        response_model=ProductResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def create_product(
        payload: ProductCreate,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> Product:
        require_role(
            context, MembershipRole.COMPANY_ADMIN, MembershipRole.INVENTORY_MANAGER
        )
        if session.scalar(
            select(Product.id).where(
                Product.tenant_id == context.tenant.id,
                Product.sku == payload.sku,
            )
        ):
            raise HTTPException(
                status_code=409, detail="Já existe um produto com esse SKU nesta empresa."
            )
        product = Product(
            tenant_id=context.tenant.id,
            sku=payload.sku,
            barcode=payload.barcode,
            ncm=payload.ncm,
            cst=payload.cst,
            name=payload.name.strip(),
            category=payload.category.strip(),
            size=payload.size,
            color=payload.color,
            description=payload.description,
            price=payload.price,
            cost_price=payload.cost_price,
            icms_rate=payload.icms_rate,
            ipi_rate=payload.ipi_rate,
            pis_rate=payload.pis_rate,
            cofins_rate=payload.cofins_rate,
            stock_quantity=payload.stock_quantity,
            image_url=str(payload.image_url) if payload.image_url else None,
            is_active=payload.is_active,
        )
        try:
            session.add(product)
            session.flush()
            if payload.stock_quantity > 0:
                session.add(
                    InventoryMovement(
                        tenant_id=context.tenant.id,
                        product_id=product.id,
                        quantity_delta=payload.stock_quantity,
                        movement_type=InventoryMovementType.INITIAL,
                        note="Saldo inicial do cadastro do produto.",
                    )
                )
            session.commit()
        except IntegrityError as error:
            session.rollback()
            if is_duplicate_sku_error(error):
                raise HTTPException(
                    status_code=409,
                    detail="Já existe um produto com esse SKU nesta empresa.",
                ) from None
            raise
        return product

    @router.patch("/admin/products/{product_id}", response_model=ProductResponse)
    def update_product(
        product_id: UUID,
        payload: ProductUpdate,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> Product:
        require_role(
            context, MembershipRole.COMPANY_ADMIN, MembershipRole.INVENTORY_MANAGER
        )
        product = get_tenant_product(session, context.tenant.id, product_id, lock=True)
        updates = payload.model_dump(exclude_unset=True)
        if "sku" in updates and session.scalar(
            select(Product.id).where(
                Product.tenant_id == context.tenant.id,
                Product.sku == updates["sku"],
                Product.id != product.id,
            )
        ):
            raise HTTPException(
                status_code=409, detail="Já existe um produto com esse SKU nesta empresa."
            )
        for field, value in updates.items():
            if field in {"name", "category"} and value is not None:
                value = value.strip()
            if field == "image_url" and value is not None:
                value = str(value)
            setattr(product, field, value)
        try:
            session.commit()
        except IntegrityError as error:
            session.rollback()
            if is_duplicate_sku_error(error):
                raise HTTPException(
                    status_code=409,
                    detail="Já existe um produto com esse SKU nesta empresa.",
                ) from None
            raise
        return product

    @router.post(
        "/admin/products/{product_id}/inventory",
        response_model=InventoryMovementResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def adjust_inventory(
        product_id: UUID,
        payload: InventoryAdjustment,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> InventoryMovement:
        require_role(
            context, MembershipRole.COMPANY_ADMIN, MembershipRole.INVENTORY_MANAGER
        )
        product = get_tenant_product(session, context.tenant.id, product_id, lock=True)
        new_quantity = product.stock_quantity + payload.quantity_delta
        if new_quantity < 0:
            raise HTTPException(
                status_code=409, detail="O saldo do estoque não pode ficar negativo."
            )
        product.stock_quantity = new_quantity
        movement = InventoryMovement(
            tenant_id=context.tenant.id,
            product_id=product.id,
            quantity_delta=payload.quantity_delta,
            movement_type=InventoryMovementType.ADJUSTMENT,
            note=payload.note,
        )
        session.add(movement)
        session.commit()
        return movement

    @router.get(
        "/admin/products/{product_id}/inventory",
        response_model=list[InventoryMovementResponse],
    )
    def list_inventory_movements(
        product_id: UUID,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
        limit: int = Query(default=100, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> list[InventoryMovement]:
        require_role(
            context,
            MembershipRole.COMPANY_ADMIN,
            MembershipRole.INVENTORY_MANAGER,
            MembershipRole.COUNTER_OPERATOR,
        )
        get_tenant_product(session, context.tenant.id, product_id)
        return list(
            session.scalars(
                select(InventoryMovement)
                .where(
                    InventoryMovement.tenant_id == context.tenant.id,
                    InventoryMovement.product_id == product_id,
                )
                .order_by(InventoryMovement.created_at.desc(), InventoryMovement.id)
                .limit(limit)
                .offset(offset)
            ).all()
        )

    @router.get("/admin/customers", response_model=list[CustomerResponse])
    def list_customers(
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
        q: str | None = Query(default=None, max_length=160),
        limit: int = Query(default=100, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> list[Customer]:
        require_role(
            context,
            MembershipRole.COMPANY_ADMIN,
            MembershipRole.COUNTER_OPERATOR,
            MembershipRole.HUMAN_SUPPORT,
        )
        query = select(Customer).where(Customer.tenant_id == context.tenant.id)
        if q:
            query = query.where(
                Customer.name.ilike(f"%{q}%")
                | Customer.phone.ilike(f"%{q}%")
                | Customer.email.ilike(f"%{q}%")
                | Customer.document.ilike(f"%{q}%")
            )
        return list(
            session.scalars(
                query.order_by(Customer.name, Customer.id).limit(limit).offset(offset)
            ).all()
        )

    @router.post(
        "/admin/customers",
        response_model=CustomerResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def create_customer(
        payload: CustomerCreate,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> Customer:
        require_role(
            context,
            MembershipRole.COMPANY_ADMIN,
            MembershipRole.COUNTER_OPERATOR,
            MembershipRole.HUMAN_SUPPORT,
        )
        if payload.marketing_opt_in and normalize_whatsapp_phone(payload.phone or "") is None:
            raise HTTPException(
                status_code=422,
                detail="Informe um telefone válido para autorizar novidades pelo WhatsApp.",
            )
        customer = Customer(
            tenant_id=context.tenant.id,
            name=payload.name.strip(),
            phone=payload.phone,
            email=str(payload.email).lower() if payload.email else None,
            document=payload.document,
            address=payload.address,
            postal_code=payload.postal_code,
            marketing_opt_in=payload.marketing_opt_in,
            marketing_opt_in_at=(
                datetime.now(timezone.utc) if payload.marketing_opt_in else None
            ),
        )
        session.add(customer)
        session.commit()
        return customer

    @router.get(
        "/admin/marketing/settings",
        response_model=MarketingSettingsResponse,
    )
    def get_marketing_settings(
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> dict:
        require_role(context, MembershipRole.COMPANY_ADMIN)
        automation = session.scalar(
            select(MarketingAutomation).where(
                MarketingAutomation.tenant_id == context.tenant.id
            )
        )
        return {
            "configured": automation is not None,
            "active": automation.is_active if automation else False,
            "meta_phone_number_id": (
                automation.meta_phone_number_id if automation else None
            ),
            "meta_template_name": (
                automation.meta_template_name if automation else None
            ),
            "meta_template_language": (
                automation.meta_template_language if automation else None
            ),
            "weekday": automation.weekday if automation else 2,
            "send_hour": automation.send_hour if automation else 10,
            "next_run_at": automation.next_run_at if automation else None,
            "last_run_at": automation.last_run_at if automation else None,
            "opted_in_customer_count": len(
                eligible_customers(session, context.tenant.id)
            ),
        }

    @router.post(
        "/admin/marketing/settings",
        response_model=MarketingSettingsResponse,
    )
    def save_marketing_settings(
        payload: MarketingSettingsUpsert,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> dict:
        require_role(context, MembershipRole.COMPANY_ADMIN)
        automation = session.scalar(
            select(MarketingAutomation).where(
                MarketingAutomation.tenant_id == context.tenant.id
            )
        )
        encrypted_token = None
        if payload.meta_access_token:
            try:
                encrypted_token = encrypt_access_token(
                    payload.meta_access_token, settings
                )
            except RuntimeError as error:
                raise HTTPException(status_code=503, detail=str(error)) from None
        elif automation is None:
            raise HTTPException(
                status_code=422,
                detail="Informe o token de acesso Meta para configurar esta empresa.",
            )
        phone_number_owner = session.scalar(
            select(MarketingAutomation.tenant_id).where(
                MarketingAutomation.meta_phone_number_id
                == payload.meta_phone_number_id,
                MarketingAutomation.tenant_id != context.tenant.id,
            )
        )
        if phone_number_owner is not None:
            raise HTTPException(
                status_code=409,
                detail="Este número Meta já está conectado a outra empresa.",
            )
        if automation is None:
            automation = MarketingAutomation(
                tenant_id=context.tenant.id,
                meta_phone_number_id=payload.meta_phone_number_id,
                meta_access_token_encrypted=encrypted_token or "",
                meta_template_name=payload.meta_template_name,
                meta_template_language=payload.meta_template_language,
                weekday=2,
                send_hour=10,
            )
            session.add(automation)
        else:
            automation.meta_phone_number_id = payload.meta_phone_number_id
            if encrypted_token:
                automation.meta_access_token_encrypted = encrypted_token
            automation.meta_template_name = payload.meta_template_name
            automation.meta_template_language = payload.meta_template_language
            automation.is_active = False
            automation.next_run_at = None
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            raise HTTPException(
                status_code=409,
                detail="Não foi possível vincular este número Meta a esta empresa.",
            ) from None
        return {
            "configured": True,
            "active": automation.is_active,
            "meta_phone_number_id": automation.meta_phone_number_id,
            "meta_template_name": automation.meta_template_name,
            "meta_template_language": automation.meta_template_language,
            "weekday": automation.weekday,
            "send_hour": automation.send_hour,
            "next_run_at": automation.next_run_at,
            "last_run_at": automation.last_run_at,
            "opted_in_customer_count": len(
                eligible_customers(session, context.tenant.id)
            ),
        }

    @router.get(
        "/admin/marketing/preview",
        response_model=MarketingPreviewResponse,
    )
    def preview_marketing_campaign(
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> dict:
        require_role(context, MembershipRole.COMPANY_ADMIN)
        product = recommend_product(session, context.tenant.id)
        if product is None:
            raise HTTPException(
                status_code=409,
                detail="Cadastre produtos ativos com estoque para gerar uma sugestão.",
            )
        automation = session.scalar(
            select(MarketingAutomation).where(
                MarketingAutomation.tenant_id == context.tenant.id
            )
        )
        catalog_url = (
            f"{settings.public_base_url.rstrip('/')}/catalog/{context.tenant.slug}"
            if settings.public_base_url
            else f"/catalog/{context.tenant.slug}"
        )
        return {
            "product_name": product.name,
            "product_category": product.category,
            "product_price": product.price,
            "eligible_customer_count": len(
                eligible_customers(session, context.tenant.id)
            ),
            "scheduled_for": (
                automation.next_run_at
                if automation and automation.next_run_at
                else next_campaign_run()
            ),
            "message_preview": (
                f"Olá, {{nome}}! Nossa sugestão da semana: {product.name} "
                f"({product.category}) por R$ {product.price}. Confira: {catalog_url}. "
                "Responda SAIR para cancelar as novidades."
            ),
        }

    @router.post(
        "/admin/marketing/automation",
        response_model=MarketingSettingsResponse,
    )
    def set_marketing_automation(
        payload: MarketingAutomationActivation,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> dict:
        require_role(context, MembershipRole.COMPANY_ADMIN)
        automation = session.scalar(
            select(MarketingAutomation).where(
                MarketingAutomation.tenant_id == context.tenant.id
            )
        )
        if automation is None:
            raise HTTPException(
                status_code=409,
                detail="Configure a conta Meta da empresa antes de ativar campanhas.",
            )
        if payload.active:
            missing = [
                name
                for name, value in (
                    ("MARKETING_ENCRYPTION_KEY", settings.marketing_encryption_key),
                    ("WHATSAPP_META_APP_SECRET", settings.whatsapp_meta_app_secret),
                    ("WHATSAPP_WEBHOOK_VERIFY_TOKEN", settings.whatsapp_webhook_verify_token),
                    ("PUBLIC_BASE_URL", settings.public_base_url),
                )
                if not value
            ]
            public_url = urlsplit(settings.public_base_url or "")
            if public_url.scheme != "https" or not public_url.netloc:
                missing.append("PUBLIC_BASE_URL HTTPS")
            if missing:
                raise HTTPException(
                    status_code=409,
                    detail="Configure as variáveis obrigatórias: " + ", ".join(missing),
                )
            automation.is_active = True
            automation.next_run_at = next_campaign_run(
                weekday=automation.weekday, hour=automation.send_hour
            )
        else:
            automation.is_active = False
            automation.next_run_at = None
        session.commit()
        return {
            "configured": True,
            "active": automation.is_active,
            "meta_phone_number_id": automation.meta_phone_number_id,
            "meta_template_name": automation.meta_template_name,
            "meta_template_language": automation.meta_template_language,
            "weekday": automation.weekday,
            "send_hour": automation.send_hour,
            "next_run_at": automation.next_run_at,
            "last_run_at": automation.last_run_at,
            "opted_in_customer_count": len(
                eligible_customers(session, context.tenant.id)
            ),
        }

    @router.get(
        "/admin/marketing/campaigns",
        response_model=list[MarketingCampaignResponse],
    )
    def list_marketing_campaigns(
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
        limit: int = Query(default=20, ge=1, le=100),
    ) -> list[MarketingCampaign]:
        require_role(context, MembershipRole.COMPANY_ADMIN)
        return list(
            session.scalars(
                select(MarketingCampaign)
                .where(MarketingCampaign.tenant_id == context.tenant.id)
                .order_by(MarketingCampaign.created_at.desc())
                .limit(limit)
            ).all()
        )

    @router.get("/webhooks/whatsapp")
    def verify_whatsapp_webhook(
        hub_mode: str | None = Query(default=None, alias="hub.mode"),
        hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
        hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
    ) -> PlainTextResponse:
        verify_token = settings.whatsapp_webhook_verify_token
        if not verify_token:
            raise HTTPException(status_code=503, detail="Webhook Meta não configurado.")
        if (
            hub_mode != "subscribe"
            or hub_verify_token is None
            or not hmac.compare_digest(hub_verify_token, verify_token)
            or hub_challenge is None
        ):
            raise HTTPException(status_code=403, detail="Verificação do webhook inválida.")
        return PlainTextResponse(hub_challenge)

    @router.post("/webhooks/whatsapp")
    async def receive_whatsapp_webhook(
        request: Request,
        session: Annotated[Session, Depends(get_session)],
    ) -> dict[str, int]:
        app_secret = settings.whatsapp_meta_app_secret
        if not app_secret:
            raise HTTPException(status_code=503, detail="Webhook Meta não configurado.")
        body = await request.body()
        signature = request.headers.get("x-hub-signature-256", "")
        expected = "sha256=" + hmac.new(
            app_secret.encode("utf-8"), body, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise HTTPException(status_code=401, detail="Assinatura Meta inválida.")
        try:
            event = json.loads(body)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Evento Meta inválido.") from None
        if not isinstance(event, dict):
            raise HTTPException(status_code=400, detail="Evento Meta inválido.")

        updated_count = 0
        entries = event.get("entry", [])
        if not isinstance(entries, list):
            raise HTTPException(status_code=400, detail="Evento Meta inválido.")
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            changes = entry.get("changes", [])
            if not isinstance(changes, list):
                continue
            for change in changes:
                if not isinstance(change, dict):
                    continue
                value = change.get("value", {})
                if not isinstance(value, dict):
                    continue
                metadata = value.get("metadata", {})
                phone_number_id = (
                    metadata.get("phone_number_id")
                    if isinstance(metadata, dict)
                    else None
                )
                if not isinstance(phone_number_id, str):
                    continue
                automation = session.scalar(
                    select(MarketingAutomation).where(
                        MarketingAutomation.meta_phone_number_id == phone_number_id
                    )
                )
                if automation is None:
                    continue
                messages = value.get("messages", [])
                if not isinstance(messages, list):
                    continue
                for message in messages:
                    if not isinstance(message, dict):
                        continue
                    text_content = message.get("text", {})
                    sender = message.get("from")
                    if not isinstance(text_content, dict) or not isinstance(sender, str):
                        continue
                    body_text = text_content.get("body", "")
                    if not isinstance(body_text, str) or body_text.strip().casefold() not in {
                        "sair",
                        "parar",
                        "cancelar",
                        "stop",
                        "unsubscribe",
                    }:
                        continue
                    sender_number = normalize_whatsapp_phone(sender)
                    if sender_number is None:
                        continue
                    contacts = list(
                        session.scalars(
                            select(Customer).where(
                                Customer.tenant_id == automation.tenant_id,
                                Customer.marketing_opt_in.is_(True),
                                Customer.phone.is_not(None),
                            )
                        ).all()
                    )
                    customer = next(
                        (
                            contact
                            for contact in contacts
                            if normalize_whatsapp_phone(contact.phone or "") == sender_number
                        ),
                        None,
                    )
                    if customer is not None:
                        customer.marketing_opt_in = False
                        customer.marketing_opt_out_at = datetime.now(timezone.utc)
                        updated_count += 1
        session.commit()
        return {"opt_outs_recorded": updated_count}

    @router.post(
        "/admin/customers/{customer_id}/marketing-consent",
        response_model=CustomerResponse,
    )
    def update_customer_marketing_consent(
        customer_id: UUID,
        payload: CustomerMarketingConsent,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> Customer:
        require_role(context, MembershipRole.COMPANY_ADMIN)
        customer = session.scalar(
            select(Customer).where(
                Customer.id == customer_id,
                Customer.tenant_id == context.tenant.id,
            )
        )
        if customer is None:
            raise HTTPException(status_code=404, detail="Cliente não encontrado.")
        if payload.marketing_opt_in and normalize_whatsapp_phone(customer.phone or "") is None:
            raise HTTPException(
                status_code=409,
                detail="Cadastre um telefone válido antes de registrar o consentimento.",
            )
        now = datetime.now(timezone.utc)
        customer.marketing_opt_in = payload.marketing_opt_in
        if payload.marketing_opt_in:
            customer.marketing_opt_in_at = now
            customer.marketing_opt_out_at = None
        else:
            customer.marketing_opt_out_at = now
        session.commit()
        return customer

    @router.post(
        "/admin/orders",
        response_model=OrderResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def create_order(
        payload: OrderCreate,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> Order:
        require_role(
            context, MembershipRole.COMPANY_ADMIN, MembershipRole.COUNTER_OPERATOR
        )
        customer = session.scalar(
            select(Customer).where(
                Customer.id == payload.customer_id,
                Customer.tenant_id == context.tenant.id,
            )
        )
        if customer is None:
            raise HTTPException(status_code=404, detail="Cliente não encontrado.")
        product_ids = sorted(item.product_id for item in payload.items)
        products = list(
            session.scalars(
                select(Product)
                .where(
                    Product.tenant_id == context.tenant.id,
                    Product.id.in_(product_ids),
                    Product.is_active.is_(True),
                )
                .order_by(Product.id)
                .with_for_update()
            ).all()
        )
        if len(products) != len(product_ids):
            raise HTTPException(
                status_code=422,
                detail="Um ou mais produtos não existem ou estão inativos nesta empresa.",
            )
        product_by_id = {product.id: product for product in products}
        order_items = []
        total = Decimal("0.00")
        for requested_item in payload.items:
            product = product_by_id[requested_item.product_id]
            line_total = (product.price * requested_item.quantity).quantize(
                CENT, rounding=ROUND_HALF_UP
            )
            if line_total > MAX_ORDER_TOTAL or total + line_total > MAX_ORDER_TOTAL:
                raise HTTPException(
                    status_code=422,
                    detail="O total do pedido excede o limite suportado.",
                )
            total += line_total
            order_items.append(
                OrderItem(
                    tenant_id=context.tenant.id,
                    product_id=product.id,
                    quantity=requested_item.quantity,
                    unit_price=product.price,
                    line_total=line_total,
                )
            )
        order = Order(
            tenant_id=context.tenant.id,
            customer_id=customer.id,
            status=OrderStatus.QUOTE,
            source=payload.source,
            fulfillment_method=payload.fulfillment_method,
            payment_method=payload.payment_method,
            total=total,
            items=order_items,
        )
        session.add(order)
        session.commit()
        return order

    @router.get("/admin/orders", response_model=list[OrderResponse])
    def list_orders(
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
        order_status: OrderStatus | None = Query(default=None, alias="status"),
        limit: int = Query(default=100, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> list[Order]:
        require_role(
            context, MembershipRole.COMPANY_ADMIN, MembershipRole.COUNTER_OPERATOR
        )
        query = select(Order).where(Order.tenant_id == context.tenant.id)
        if order_status is not None:
            query = query.where(Order.status == order_status)
        return list(
            session.scalars(
                query.order_by(Order.created_at.desc(), Order.id).limit(limit).offset(offset)
            ).all()
        )

    @router.get("/admin/orders/{order_id}", response_model=OrderResponse)
    def get_order(
        order_id: UUID,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> Order:
        require_role(
            context, MembershipRole.COMPANY_ADMIN, MembershipRole.COUNTER_OPERATOR
        )
        return get_tenant_order(session, context.tenant.id, order_id)

    @router.patch("/admin/orders/{order_id}/status", response_model=OrderResponse)
    def update_order_status(
        order_id: UUID,
        payload: OrderStatusUpdate,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> Order:
        require_role(
            context, MembershipRole.COMPANY_ADMIN, MembershipRole.COUNTER_OPERATOR
        )
        order = get_tenant_order(session, context.tenant.id, order_id, lock=True)
        current_status = OrderStatus(order.status)
        if payload.status not in ORDER_TRANSITIONS[current_status]:
            raise HTTPException(
                status_code=409,
                detail=f"Transição de {current_status.value} para {payload.status.value} não permitida.",
            )
        if payload.status == OrderStatus.READY_FOR_PICKUP and (
            order.fulfillment_method != FulfillmentMethod.PICKUP
        ):
            raise HTTPException(
                status_code=409,
                detail="Somente pedidos com retirada podem ficar prontos para retirada.",
            )
        if payload.status == OrderStatus.IN_TRANSIT and (
            order.fulfillment_method != FulfillmentMethod.DELIVERY
        ):
            raise HTTPException(
                status_code=409,
                detail="Somente pedidos com entrega podem ficar em trânsito.",
            )
        if payload.status == OrderStatus.COMPLETED:
            if (
                order.fulfillment_method == FulfillmentMethod.PICKUP
                and current_status != OrderStatus.READY_FOR_PICKUP
            ) or (
                order.fulfillment_method == FulfillmentMethod.DELIVERY
                and current_status != OrderStatus.IN_TRANSIT
            ):
                raise HTTPException(
                    status_code=409,
                    detail="A modalidade exige que o pedido passe pelo estado de atendimento anterior.",
                )
            order_items = sorted(order.items, key=lambda item: item.product_id)
            products = [
                get_tenant_product(
                    session, context.tenant.id, item.product_id, lock=True
                )
                for item in order_items
            ]
            for item, product in zip(order_items, products, strict=True):
                if product.stock_quantity < item.quantity:
                    raise HTTPException(
                        status_code=409,
                        detail=f"Estoque insuficiente para o produto {product.sku}.",
                    )
            for item, product in zip(order_items, products, strict=True):
                product.stock_quantity -= item.quantity
                session.add(
                    InventoryMovement(
                        tenant_id=context.tenant.id,
                        product_id=product.id,
                        quantity_delta=-item.quantity,
                        movement_type=InventoryMovementType.SALE,
                        reference_id=order.id,
                        note="Baixa de estoque pela conclusão do pedido.",
                    )
                )
        order.status = payload.status
        session.commit()
        return order

    @router.get("/admin/employees", response_model=list[EmployeeResponse])
    def list_employees(
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> list[dict]:
        require_role(context, MembershipRole.COMPANY_ADMIN)
        memberships = session.scalars(
            select(TenantMembership)
            .where(TenantMembership.tenant_id == context.tenant.id)
            .order_by(TenantMembership.created_at, TenantMembership.id)
        ).all()
        return [
            {
                "id": membership.id,
                "user_id": membership.user_id,
                "email": membership.user.email,
                "display_name": membership.display_name,
                "role": membership.role,
                "is_active": membership.is_active and membership.user.is_active,
                "created_at": membership.created_at,
            }
            for membership in memberships
        ]

    @router.post(
        "/admin/employees",
        response_model=EmployeeResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def create_employee(
        payload: EmployeeCreate,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> dict:
        require_role(context, MembershipRole.COMPANY_ADMIN)
        email = str(payload.email).lower()
        if session.scalar(select(User.id).where(User.email == email)):
            raise HTTPException(
                status_code=409,
                detail="Este e-mail já possui uma conta. Use outro endereço.",
            )
        user = User(email=email, password_hash=hash_password(payload.password))
        membership = TenantMembership(
            tenant_id=context.tenant.id,
            user=user,
            display_name=payload.display_name,
            role=payload.role,
            is_active=True,
        )
        session.add(membership)
        session.commit()
        return {
            "id": membership.id,
            "user_id": user.id,
            "email": user.email,
            "display_name": membership.display_name,
            "role": membership.role,
            "is_active": membership.is_active,
            "created_at": membership.created_at,
        }

    @router.patch("/admin/employees/{membership_id}", response_model=EmployeeResponse)
    def update_employee(
        membership_id: UUID,
        payload: EmployeeUpdate,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> dict:
        require_role(context, MembershipRole.COMPANY_ADMIN)
        membership = session.scalar(
            select(TenantMembership)
            .where(
                TenantMembership.id == membership_id,
                TenantMembership.tenant_id == context.tenant.id,
            )
            .with_for_update()
        )
        if membership is None:
            raise HTTPException(status_code=404, detail="Funcionário não encontrado.")
        updates = payload.model_dump(exclude_unset=True)
        next_role = updates.get("role", membership.role)
        next_active = updates.get("is_active", membership.is_active)
        if membership.user_id == context.user.id and next_active is False:
            raise HTTPException(
                status_code=409,
                detail="Não é possível desativar o próprio acesso.",
            )
        if (
            membership.role == MembershipRole.COMPANY_ADMIN
            and membership.is_active
            and (
                next_role != MembershipRole.COMPANY_ADMIN
                or not next_active
            )
        ):
            other_admin = session.scalar(
                select(TenantMembership.id)
                .join(User)
                .where(
                    TenantMembership.tenant_id == context.tenant.id,
                    TenantMembership.id != membership.id,
                    TenantMembership.role == MembershipRole.COMPANY_ADMIN,
                    TenantMembership.is_active.is_(True),
                    User.is_active.is_(True),
                )
                .limit(1)
            )
            if other_admin is None:
                raise HTTPException(
                    status_code=409,
                    detail="A empresa precisa manter ao menos uma administradora ativa.",
                )
        for field, value in updates.items():
            setattr(membership, field, value)
        session.commit()
        return {
            "id": membership.id,
            "user_id": membership.user_id,
            "email": membership.user.email,
            "display_name": membership.display_name,
            "role": membership.role,
            "is_active": membership.is_active and membership.user.is_active,
            "created_at": membership.created_at,
        }

    @router.get("/admin/suppliers", response_model=list[SupplierResponse])
    def list_suppliers(
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
        q: str | None = Query(default=None, max_length=160),
        limit: int = Query(default=100, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> list[Supplier]:
        require_role(context, MembershipRole.COMPANY_ADMIN, MembershipRole.INVENTORY_MANAGER)
        query = select(Supplier).where(Supplier.tenant_id == context.tenant.id)
        if q:
            query = query.where(Supplier.name.ilike(f"%{q}%"))
        return list(
            session.scalars(
                query.order_by(Supplier.name, Supplier.id).limit(limit).offset(offset)
            ).all()
        )

    @router.post(
        "/admin/suppliers",
        response_model=SupplierResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def create_supplier(
        payload: SupplierCreate,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> Supplier:
        require_role(context, MembershipRole.COMPANY_ADMIN, MembershipRole.INVENTORY_MANAGER)
        supplier = Supplier(
            tenant_id=context.tenant.id,
            name=payload.name,
            document=payload.document,
            contact_name=payload.contact_name,
            phone=payload.phone,
            email=str(payload.email).lower() if payload.email else None,
        )
        session.add(supplier)
        session.commit()
        return supplier

    @router.get("/admin/purchases", response_model=list[PurchaseResponse])
    def list_purchases(
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
        limit: int = Query(default=100, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> list[Purchase]:
        require_role(context, MembershipRole.COMPANY_ADMIN, MembershipRole.INVENTORY_MANAGER)
        return list(
            session.scalars(
                select(Purchase)
                .where(Purchase.tenant_id == context.tenant.id)
                .order_by(Purchase.created_at.desc(), Purchase.id)
                .limit(limit)
                .offset(offset)
            ).all()
        )

    @router.post(
        "/admin/purchases/import-nfe",
        response_model=PurchaseImportResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def import_nfe(
        payload: PurchaseImportRequest,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> dict:
        require_role(context, MembershipRole.COMPANY_ADMIN, MembershipRole.INVENTORY_MANAGER)
        try:
            invoice = parse_nfe(payload.xml)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

        if session.scalar(
            select(Purchase.id).where(
                Purchase.tenant_id == context.tenant.id,
                Purchase.invoice_access_key == invoice.access_key,
            )
        ):
            raise HTTPException(
                status_code=409,
                detail=f"A NF-e {invoice.number} já foi importada.",
            )

        suppliers = session.scalars(
            select(Supplier).where(Supplier.tenant_id == context.tenant.id)
        ).all()
        normalized_document = "".join(
            character for character in invoice.supplier_document if character.isdigit()
        )
        supplier = next(
            (
                item
                for item in suppliers
                if item.document
                and "".join(character for character in item.document if character.isdigit())
                == normalized_document
            ),
            None,
        )
        if supplier is None:
            supplier = Supplier(
                tenant_id=context.tenant.id,
                name=invoice.supplier_name,
                document=normalized_document,
            )
            session.add(supplier)
            session.flush()

        product_by_id: dict[UUID, Product] = {}
        product_for_line: list[tuple[NfeItem, Product]] = []
        created_products = 0
        products_by_barcode: dict[str, list[Product]] = {}
        products_by_sku: dict[str, Product] = {}
        for product in session.scalars(
            select(Product).where(Product.tenant_id == context.tenant.id)
        ):
            products_by_sku[product.sku] = product
            if product.barcode:
                products_by_barcode.setdefault(product.barcode, []).append(product)

        for item in invoice.items[:MAX_NFE_ITEMS]:
            matched = None
            if item.barcode and item.barcode in products_by_barcode:
                matches = products_by_barcode[item.barcode]
                if len(matches) > 1:
                    raise HTTPException(
                        status_code=409,
                        detail=f"Há mais de um produto cadastrado com o código de barras {item.barcode}.",
                    )
                matched = matches[0]
            if matched is None:
                matched = products_by_sku.get(item.code)
                if matched is not None and item.barcode and matched.barcode not in {
                    None,
                    item.barcode,
                }:
                    matched = None

            if matched is None:
                sku = item.code if re.fullmatch(r"[A-Za-z0-9._-]{1,64}", item.code) else ""
                existing_sku = products_by_sku.get(sku) if sku else None
                if existing_sku is not None:
                    sku = ""
                if not sku:
                    sku = f"NF-{hashlib.sha256(f'{invoice.access_key}:{item.code}'.encode()).hexdigest()[:16].upper()}"
                    suffix = 1
                    while sku in products_by_sku:
                        sku = f"NF-{hashlib.sha256(f'{invoice.access_key}:{item.code}:{suffix}'.encode()).hexdigest()[:16].upper()}"
                        suffix += 1
                matched = Product(
                    tenant_id=context.tenant.id,
                    sku=sku,
                    barcode=item.barcode,
                    ncm=item.ncm,
                    cst=item.cst,
                    name=item.name,
                    category="Importado por NF-e",
                    price=item.unit_cost.quantize(CENT, rounding=ROUND_HALF_UP),
                    cost_price=item.unit_cost.quantize(CENT, rounding=ROUND_HALF_UP),
                    stock_quantity=Decimal("0"),
                    is_active=True,
                )
                session.add(matched)
                session.flush()
                products_by_sku[matched.sku] = matched
                if matched.barcode:
                    products_by_barcode.setdefault(matched.barcode, []).append(matched)
                created_products += 1
            elif item.barcode and matched.barcode is None:
                matched.barcode = item.barcode

            product_by_id[matched.id] = matched
            product_for_line.append((item, matched))

        grouped_items: dict[UUID, tuple[Decimal, Decimal]] = {}
        for item, product in product_for_line:
            quantity, total_cost = grouped_items.get(
                product.id, (Decimal("0"), Decimal("0"))
            )
            grouped_items[product.id] = (
                quantity + item.quantity,
                total_cost + item.quantity * item.unit_cost,
            )

        purchase_items = []
        for product_id, (quantity, total_cost) in sorted(grouped_items.items()):
            unit_cost = (total_cost / quantity).quantize(CENT, rounding=ROUND_HALF_UP)
            line_total = (quantity * unit_cost).quantize(CENT, rounding=ROUND_HALF_UP)
            purchase_items.append(
                PurchaseItem(
                    tenant_id=context.tenant.id,
                    product_id=product_id,
                    quantity=quantity,
                    unit_cost=unit_cost,
                    line_total=line_total,
                )
            )

        purchase = Purchase(
            tenant_id=context.tenant.id,
            supplier_id=supplier.id,
            invoice_access_key=invoice.access_key,
            invoice_number=invoice.number,
            status="received",
            total=invoice.total,
            items=purchase_items,
        )
        session.add(purchase)
        session.flush()
        for item in purchase.items:
            product = product_by_id[item.product_id]
            product.stock_quantity += item.quantity
            session.add(
                InventoryMovement(
                    tenant_id=context.tenant.id,
                    product_id=product.id,
                    quantity_delta=item.quantity,
                    movement_type=InventoryMovementType.PURCHASE,
                    reference_id=purchase.id,
                    note=f"Entrada pela NF-e {invoice.number}.",
                )
            )
        session.add(
            FinancialEntry(
                tenant_id=context.tenant.id,
                entry_type="payable",
                description=f"NF-e {invoice.number} - {supplier.name}",
                amount=invoice.total,
                due_date=date.today(),
                status="pending",
            )
        )
        try:
            session.commit()
        except IntegrityError as error:
            session.rollback()
            if session.scalar(
                select(Purchase.id).where(
                    Purchase.tenant_id == context.tenant.id,
                    Purchase.invoice_access_key == invoice.access_key,
                )
            ):
                raise HTTPException(
                    status_code=409,
                    detail=f"A NF-e {invoice.number} já foi importada.",
                ) from error
            raise
        session.refresh(purchase)
        return {"purchase": purchase, "created_products": created_products}

    @router.post(
        "/admin/purchases",
        response_model=PurchaseResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def create_purchase(
        payload: PurchaseCreate,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> Purchase:
        require_role(context, MembershipRole.COMPANY_ADMIN, MembershipRole.INVENTORY_MANAGER)
        supplier = session.scalar(
            select(Supplier).where(
                Supplier.id == payload.supplier_id,
                Supplier.tenant_id == context.tenant.id,
            )
        )
        if supplier is None:
            raise HTTPException(status_code=404, detail="Fornecedor não encontrado.")
        requested = sorted(payload.items, key=lambda item: item.product_id)
        products = list(
            session.scalars(
                select(Product)
                .where(
                    Product.tenant_id == context.tenant.id,
                    Product.id.in_([item.product_id for item in requested]),
                )
                .order_by(Product.id)
                .with_for_update()
            ).all()
        )
        if len(products) != len(requested):
            raise HTTPException(
                status_code=422,
                detail="Um ou mais produtos não existem nesta empresa.",
            )
        total = Decimal("0.00")
        purchase_items = []
        for item in requested:
            line_total = (item.quantity * item.unit_cost).quantize(
                CENT, rounding=ROUND_HALF_UP
            )
            total += line_total
            if total > MAX_ORDER_TOTAL:
                raise HTTPException(
                    status_code=422,
                    detail="O valor da compra excede o limite suportado.",
                )
            purchase_items.append(
                PurchaseItem(
                    tenant_id=context.tenant.id,
                    product_id=item.product_id,
                    quantity=item.quantity,
                    unit_cost=item.unit_cost,
                    line_total=line_total,
                )
            )
        purchase = Purchase(
            tenant_id=context.tenant.id,
            supplier_id=supplier.id,
            status="draft",
            total=total,
            items=purchase_items,
        )
        session.add(purchase)
        session.commit()
        return purchase

    @router.patch(
        "/admin/purchases/{purchase_id}/status",
        response_model=PurchaseResponse,
    )
    def update_purchase_status(
        purchase_id: UUID,
        payload: PurchaseStatusUpdate,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> Purchase:
        require_role(context, MembershipRole.COMPANY_ADMIN, MembershipRole.INVENTORY_MANAGER)
        purchase = session.scalar(
            select(Purchase)
            .where(
                Purchase.id == purchase_id,
                Purchase.tenant_id == context.tenant.id,
            )
            .with_for_update()
        )
        if purchase is None:
            raise HTTPException(status_code=404, detail="Compra não encontrada.")
        if purchase.status != "draft":
            raise HTTPException(
                status_code=409,
                detail="Somente compras em rascunho podem ser recebidas ou canceladas.",
            )
        if payload.status == "received":
            items = sorted(purchase.items, key=lambda item: item.product_id)
            products = [
                get_tenant_product(
                    session, context.tenant.id, item.product_id, lock=True
                )
                for item in items
            ]
            for item, product in zip(items, products, strict=True):
                product.stock_quantity += item.quantity
                session.add(
                    InventoryMovement(
                        tenant_id=context.tenant.id,
                        product_id=product.id,
                        quantity_delta=item.quantity,
                        movement_type=InventoryMovementType.PURCHASE,
                        reference_id=purchase.id,
                        note="Entrada de estoque pela recepção de compra.",
                    )
                )
            supplier = session.scalar(
                select(Supplier).where(
                    Supplier.id == purchase.supplier_id,
                    Supplier.tenant_id == context.tenant.id,
                )
            )
            if supplier is None:
                raise HTTPException(
                    status_code=409,
                    detail="O fornecedor associado à compra não está disponível.",
                )
            session.add(
                FinancialEntry(
                    tenant_id=context.tenant.id,
                    entry_type="payable",
                    description=f"Compra recebida - {supplier.name}",
                    amount=purchase.total,
                    due_date=date.today(),
                    status="pending",
                )
            )
        purchase.status = payload.status
        session.commit()
        return purchase

    @router.get("/admin/finance", response_model=list[FinancialEntryResponse])
    def list_financial_entries(
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
        entry_status: str | None = Query(default=None, alias="status", pattern="^(pending|settled|cancelled)$"),
        limit: int = Query(default=100, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> list[FinancialEntry]:
        require_role(context, MembershipRole.COMPANY_ADMIN)
        query = select(FinancialEntry).where(
            FinancialEntry.tenant_id == context.tenant.id
        )
        if entry_status:
            query = query.where(FinancialEntry.status == entry_status)
        return list(
            session.scalars(
                query.order_by(FinancialEntry.due_date, FinancialEntry.id)
                .limit(limit)
                .offset(offset)
            ).all()
        )

    @router.post(
        "/admin/finance",
        response_model=FinancialEntryResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def create_financial_entry(
        payload: FinancialEntryCreate,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> FinancialEntry:
        require_role(context, MembershipRole.COMPANY_ADMIN)
        entry = FinancialEntry(
            tenant_id=context.tenant.id,
            entry_type=payload.entry_type,
            description=payload.description,
            amount=payload.amount,
            due_date=payload.due_date,
            status="pending",
        )
        session.add(entry)
        session.commit()
        return entry

    @router.patch(
        "/admin/finance/{entry_id}/settle",
        response_model=FinancialEntryResponse,
    )
    def settle_financial_entry(
        entry_id: UUID,
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
    ) -> FinancialEntry:
        require_role(context, MembershipRole.COMPANY_ADMIN)
        entry = session.scalar(
            select(FinancialEntry)
            .where(
                FinancialEntry.id == entry_id,
                FinancialEntry.tenant_id == context.tenant.id,
            )
            .with_for_update()
        )
        if entry is None:
            raise HTTPException(status_code=404, detail="Lançamento não encontrado.")
        if entry.status != "pending":
            raise HTTPException(
                status_code=409,
                detail="Somente lançamentos pendentes podem ser baixados.",
            )
        entry.status = "settled"
        entry.settled_at = datetime.now(timezone.utc)
        session.commit()
        return entry

    @router.get("/admin/access-logs", response_model=list[AccessLogResponse])
    def list_access_logs(
        context: Annotated[AuthContext, Depends(current_context)],
        session: Annotated[Session, Depends(get_session)],
        limit: int = Query(default=100, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> list[AccessLog]:
        require_role(context, MembershipRole.COMPANY_ADMIN)
        return list(
            session.scalars(
                select(AccessLog)
                .where(AccessLog.tenant_id == context.tenant.id)
                .order_by(AccessLog.created_at.desc(), AccessLog.id)
                .limit(limit)
                .offset(offset)
            ).all()
        )

    app.include_router(router)
    return app


def create_app_from_environment() -> FastAPI:
    from commercial_platform.config import Settings
    from commercial_platform.database import create_session_factory

    settings = Settings.from_environment()
    return create_app(settings, create_session_factory(settings))
