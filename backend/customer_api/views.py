"""
Customer API views — all endpoints under /api/customer/
JWT required for all except auth + public QR resolve.
"""
from __future__ import annotations
import logging
import secrets
import time
import jwt as pyjwt
from datetime import datetime
from django.conf import settings
from django.core.mail import send_mail
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework import status

from .serializers import (
    CustomerRegisterSerializer, CustomerLoginSerializer, CustomerPinLoginSerializer,
    ChangePasswordSerializer, CompleteRegistrationSerializer, ForgotPasswordSerializer,
    CustomerProfileSerializer, VehicleSerializer, VehicleUpdateSerializer,
    AppointmentCreateSerializer, EstimateActionSerializer,
    DocumentCreateSerializer,
    pw_hash, pw_check, new_id, now_iso,
    ConviteUsarSerializer,
)
from . import services
from . import auth_store

logger = logging.getLogger(__name__)

# ── Rate limiting (anti brute-force) ──────────────────────────────────────────
LOGIN_MAX_ATTEMPTS = 10
LOGIN_WINDOW_SECONDS = 15 * 60
FORGOT_MAX_ATTEMPTS = 5
FORGOT_WINDOW_SECONDS = 60 * 60
# Consulta de placa: limite por cliente p/ não queimar créditos do provedor.
PLATE_MAX_ATTEMPTS = 20
PLATE_WINDOW_SECONDS = 60 * 60


# ── Auth helpers ───────────────────────────────────────────────────────────────

def _make_tokens(customer_id: str, name: str) -> dict:
    from rest_framework_simplejwt.tokens import RefreshToken as RT
    refresh = RT()
    refresh["customer_id"] = customer_id
    refresh["name"] = name
    refresh.payload["sub"] = customer_id
    return {
        "access": str(refresh.access_token),
        "refresh": str(refresh),
        "customer_id": customer_id,
        "name": name,
    }


def _set_refresh_cookie(response, refresh_token: str):
    """Guarda o refresh token num cookie httpOnly — o JS nunca o lê (anti-XSS)."""
    response.set_cookie(
        settings.REFRESH_COOKIE_NAME, refresh_token,
        max_age=settings.REFRESH_COOKIE_MAX_AGE, httponly=True,
        secure=settings.REFRESH_COOKIE_SECURE, samesite=settings.REFRESH_COOKIE_SAMESITE,
        path=settings.REFRESH_COOKIE_PATH,
    )
    return response


def _auth_response(body: dict, tokens: dict, status_code: int = status.HTTP_200_OK):
    """Monta a resposta de auth: access no corpo, refresh só no cookie httpOnly."""
    refresh = tokens.pop("refresh", None)
    resp = Response({**tokens, **body}, status=status_code)
    if refresh:
        _set_refresh_cookie(resp, refresh)
    return resp


def _decode_bearer(request):
    auth = request.META.get("HTTP_AUTHORIZATION", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth.split(" ", 1)[1]
    try:
        payload = pyjwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"])
        cid = payload.get("customer_id") or payload.get("sub")
        return {"id": cid, "name": payload.get("name", "")}
    except Exception:
        return None


# Trava de pré-cadastro: a conta que entrou com o PIN da oficina e ainda não
# escolheu senha (sem `pwhash`) fica restrita ao fluxo de finalização. 
# O app mantém o cliente travado na tela de completar cadastro até 
# concluir (403 aqui = trava também no servidor).
# Atenção: `/customer/me/change-password` fica FORA da lista de propósito;
# permitir troca de senha sem senha anterior burlaria a finalização do cadastro.
_PRECADASTRO_ALLOWED_SUFFIXES = (
    "/customer/me/complete",
    "/customer/me",
    "/customer/auth/logout",
)


def _require_auth(request):
    c = _decode_bearer(request)
    if not c or not c.get("id"):
        return None, Response({"detail": "Não autenticado"}, status=status.HTTP_401_UNAUTHORIZED)

    try:
        customer = services.get_customer_by_id(c["id"])
    except Exception as exc:
        return None, _supabase_err(exc)
    if customer is not None and not customer.get("pwhash"):
        path = request.path_info
        if not any(path.endswith(s) for s in _PRECADASTRO_ALLOWED_SUFFIXES):
            return None, Response(
                {"detail": "Finalize seu cadastro para usar o app.", "code": "registration_required"},
                status=status.HTTP_403_FORBIDDEN,
            )
    return c, None


def _supabase_err(exc=None, detail: str = "Serviço temporariamente indisponível"):
    """Loga a exceção real no servidor e devolve uma mensagem genérica — nunca
    expõe detalhes internos (stack, credenciais em URLs, etc.) ao cliente."""
    if exc is not None:
        logger.error("Erro no acesso ao Supabase: %s", exc, exc_info=True)
    return Response({"detail": detail}, status=status.HTTP_503_SERVICE_UNAVAILABLE)


@api_view(["GET"])
@permission_classes([AllowAny])
def api_root(request):
    return Response({"status": "ok", "version": "1.0"})


# ══════════════════════════════════════════════════════════════════════════════
# AUTH
# ══════════════════════════════════════════════════════════════════════════════

@api_view(["POST"])
@permission_classes([AllowAny])
def register(request):
    s = CustomerRegisterSerializer(data=request.data)
    if not s.is_valid():
        return Response(s.errors, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    d = s.validated_data
    try:
        if services.get_customer_by_email(d["email"]):
            return Response({"detail": "E-mail já cadastrado"}, status=status.HTTP_409_CONFLICT)

        cid = new_id()
        services.create_customer({
            "id": cid,
            "name": d["name"],
            "email": d["email"],
            "phone": d["phone"],
            "pwhash": pw_hash(d["password"]),
            "created_at": now_iso(),
            "updated_at": now_iso(),
        })
    except Exception as exc:
        return _supabase_err(exc)

    _issue_email_verification(cid, d["email"])
    tokens = _make_tokens(cid, d["name"])
    return _auth_response(
        {"customer": {"id": cid, "name": d["name"], "email": d["email"], "email_verified": False}},
        tokens, status.HTTP_201_CREATED,
    )


@api_view(["POST"])
@permission_classes([AllowAny])
def login(request):
    s = CustomerLoginSerializer(data=request.data)
    if not s.is_valid():
        return Response(s.errors, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    d = s.validated_data
    email = d["email"]

    # Anti brute-force: bloqueia após muitas tentativas por e-mail na janela.
    if not auth_store.is_allowed(email, "login", max_attempts=LOGIN_MAX_ATTEMPTS, window_seconds=LOGIN_WINDOW_SECONDS):
        return Response(
            {"detail": "Muitas tentativas. Aguarde alguns minutos e tente novamente."},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    try:
        customer = services.get_customer_by_email(email)
    except Exception as exc:
        return _supabase_err(exc)

    if not customer or not pw_check(d["password"], customer.get("pwhash") or ""):
        auth_store.record_attempt(email, "login")
        return Response({"detail": "E-mail ou senha incorretos"}, status=status.HTTP_401_UNAUTHORIZED)

    auth_store.clear_attempts(email, "login")  # sucesso zera o contador
    tokens = _make_tokens(customer["id"], customer["name"])
    return _auth_response({
        "customer": {
            "id": customer["id"], "name": customer["name"], "email": customer["email"],
            "email_verified": customer.get("email_verified", False),
        },
    }, tokens)


@api_view(["POST"])
@permission_classes([AllowAny])
def pin_login(request):
    """Login com PIN de pré-cadastro: a oficina gave um PIN de 6 dígitos ao
    cliente no cadastro de balcão; ele entra com documento + PIN.

    Atualiza o MESMO registro — não cria conta nova: quando o PIN bate com um
    pré-cadastro (origem "oficina"), esse registro é promovido a conta do app
    (`origem='app'`) e o vínculo com a oficina continua de pé. O cliente
    completa o cadastro depois (escolhe a senha) em /customer/me/complete."""
    s = CustomerPinLoginSerializer(data=request.data)
    if not s.is_valid():
        return Response(s.errors, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    d = s.validated_data
    documento, pincode = d["documento"], d["pincode"]

    # PIN tem só 1 milhão de combinações: rate limit por documento, igual ao login.
    if not auth_store.is_allowed(documento, "pin_login", max_attempts=LOGIN_MAX_ATTEMPTS, window_seconds=LOGIN_WINDOW_SECONDS):
        return Response(
            {"detail": "Muitas tentativas. Aguarde alguns minutos e tente novamente."},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    try:
        candidates = services.get_customers_by_document(documento)
    except Exception as exc:
        return _supabase_err(exc)

    matched = next(
        (c for c in candidates if c.get("pin_hash") and pw_check(pincode, c["pin_hash"])), None
    )
    if not matched:
        auth_store.record_attempt(documento, "pin_login")
        return Response({"detail": "Documento ou PIN incorretos"}, status=status.HTTP_401_UNAUTHORIZED)

    auth_store.clear_attempts(documento, "pin_login")

    # Pré-cadastro da oficina: o login em si NÃO promove o registro — a promoção
    # (origem "oficina" → "app") só acontece no complete_registration, porque o
    # banco exige pwhash para conta do app (constraint customers_conta_check).
    # Aqui apenas logamos no MESMO registro (sem criar nada) e devolvemos JWT.
    era_precadastro = (matched.get("origem") or "app") != "app"
    tokens = _make_tokens(matched["id"], matched["name"])
    return _auth_response({
        "customer": {
            "id": matched["id"], "name": matched["name"],
            "email": matched.get("email"),
            "email_verified": matched.get("email_verified", False),
        },
        # O login só pediu documento + PIN: o app conduz a finalização do
        # cadastro (senha, e-mail) enquanto faltarem essas informações.
        "precadastro": era_precadastro,
        "completar_cadastro": not matched.get("pwhash"),
    }, tokens)


@api_view(["POST"])
def complete_registration(request):
    """Finaliza o cadastro de quem entrou com PIN: escolhe a senha (e informa
    e-mail/telefone se ainda não tiver). Só funciona enquanto a conta não tem
    senha — depois disso a troca é pelo fluxo de senha normal."""
    c, err = _require_auth(request)
    if err:
        return err

    s = CompleteRegistrationSerializer(data=request.data)
    if not s.is_valid():
        return Response(s.errors, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    try:
        customer = services.get_customer_by_id(c["id"])
        if not customer:
            return Response({"detail": "Cliente não encontrado"}, status=status.HTTP_404_NOT_FOUND)
        if customer.get("pwhash"):
            return Response(
                {"detail": "Esta conta já tem senha. Use a tela de alteração de senha."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        d = s.validated_data
        updates = {"pwhash": pw_hash(d["password"]), "updated_at": now_iso()}
        # Destrói o PIN de pré-cadastro: terminou o registro, a conta deixa de
        # ser acessível por documento + PIN (quem deixou o PIN de lado — ex.: um
        # funcionário da oficina — não consegue mais entrar por ele).
        updates["pin_hash"] = None

        email = (d.get("email") or "").strip().lower()
        if email:
            outro = services.get_customer_by_email(email)
            if outro and str(outro["id"]) != str(customer["id"]):
                return Response({"detail": "E-mail já cadastrado"}, status=status.HTTP_409_CONFLICT)
            updates["email"] = email
            updates["email_verified"] = False

        phone = (d.get("phone") or "").strip()
        if phone:
            updates["phone"] = phone

        services.update_customer(c["id"], updates)
        # Agora sim a conta tem senha: promove o MESMO registro de pré-cadastro
        # (origem "oficina" → "app", idempotente). O vínculo com a oficina fica.
        services.promover_para_app(c["id"])
    except Exception as exc:
        return _supabase_err(exc)

    return Response({"detail": "Cadastro finalizado com sucesso!"})


@api_view(["POST"])
@permission_classes([AllowAny])
def token_refresh(request):
    # Prioriza o cookie httpOnly; body só como fallback (clientes antigos/curl).
    refresh_token = request.COOKIES.get(settings.REFRESH_COOKIE_NAME) or request.data.get("refresh")
    if not refresh_token:
        return Response({"detail": "refresh token obrigatório"}, status=status.HTTP_400_BAD_REQUEST)
    try:
        from rest_framework_simplejwt.tokens import RefreshToken as RT
        token = RT(refresh_token)
        return Response({"access": str(token.access_token)})
    except Exception:
        return Response({"detail": "Sessão expirada. Faça login novamente."}, status=status.HTTP_401_UNAUTHORIZED)


@api_view(["POST"])
@permission_classes([AllowAny])
def logout(request):
    """Encerra a sessão apagando o cookie httpOnly do refresh token."""
    resp = Response({"detail": "Sessão encerrada"})
    resp.delete_cookie(settings.REFRESH_COOKIE_NAME, path=settings.REFRESH_COOKIE_PATH)
    return resp


@api_view(["GET"])
@permission_classes([AllowAny])
def push_public_key(request):
    """Chave pública VAPID + flag de disponibilidade (o front usa p/ se inscrever)."""
    from . import push
    return Response({"enabled": push.is_enabled(), "publicKey": push.public_key()})


@api_view(["POST"])
@permission_classes([AllowAny])
def push_subscribe(request):
    """Registra (upsert por endpoint) a inscrição de Web Push do dispositivo."""
    from .models import PushSubscription

    c, err = _require_auth(request)
    if err:
        return err

    data = request.data or {}
    endpoint = data.get("endpoint")
    keys = data.get("keys") or {}
    p256dh, auth = keys.get("p256dh"), keys.get("auth")
    if not endpoint or not p256dh or not auth:
        return Response({"detail": "Inscrição inválida"}, status=status.HTTP_400_BAD_REQUEST)

    try:
        PushSubscription.objects.update_or_create(
            endpoint=endpoint,
            defaults={
                "customer_id": c["id"], "p256dh": p256dh, "auth": auth,
                "user_agent": (request.META.get("HTTP_USER_AGENT", "") or "")[:255],
            },
        )
    except Exception as exc:
        return _supabase_err(exc)
    return Response({"detail": "Inscrito"}, status=status.HTTP_201_CREATED)


@api_view(["POST"])
@permission_classes([AllowAny])
def push_unsubscribe(request):
    """Remove a inscrição do dispositivo (só a do próprio cliente)."""
    from .models import PushSubscription

    c, err = _require_auth(request)
    if err:
        return err

    endpoint = (request.data or {}).get("endpoint")
    if not endpoint:
        return Response({"detail": "endpoint obrigatório"}, status=status.HTTP_400_BAD_REQUEST)
    PushSubscription.objects.filter(customer_id=c["id"], endpoint=endpoint).delete()
    return Response({"detail": "Cancelado"})


@api_view(["GET"])
@permission_classes([AllowAny])
def plate_lookup(request):
    """Pré-preenche marca/modelo/ano/cor a partir da placa (provedor externo).

    Envelope 200: {available, found, vehicle}. `available=false` quando nenhum
    provedor está configurado — o front cai no preenchimento manual sem erro.
    Rate-limited por cliente para não queimar créditos do provedor.
    """
    from . import plate_lookup as pl

    c, err = _require_auth(request)
    if err:
        return err

    plate = (request.GET.get("plate") or "").strip()
    if not plate:
        return Response({"detail": "Placa obrigatória"}, status=status.HTTP_400_BAD_REQUEST)

    if not pl.is_enabled():
        return Response({"available": False, "found": False, "vehicle": None})

    if not auth_store.is_allowed(c["id"], "plate", max_attempts=PLATE_MAX_ATTEMPTS, window_seconds=PLATE_WINDOW_SECONDS):
        return Response(
            {"detail": "Muitas consultas. Tente novamente mais tarde."},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )
    auth_store.record_attempt(c["id"], "plate")

    data = pl.lookup_plate(plate)
    return Response({"available": True, "found": bool(data), "vehicle": data})


def _send_reset_email(email: str, token: str):
    link = f"{settings.FRONTEND_URL}/recuperar-senha?token={token}"
    try:
        send_mail(
            subject="Redefinição de senha — RevisaCar",
            message=(
                "Olá,\n\nRecebemos um pedido para redefinir a senha da sua conta RevisaCar.\n\n"
                f"Use o link abaixo (válido por 15 minutos):\n{link}\n\n"
                "Se não foi você, ignore este e-mail."
            ),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[email],
            fail_silently=False,
        )
    except Exception as exc:
        logger.error("[reset] falha ao enviar e-mail para %s: %s", email, exc)


VERIFY_TOKEN_LIFETIME_SECONDS = 24 * 60 * 60


def _issue_email_verification(customer_id: str, email: str):
    """Gera token de verificação, guarda (hash) e envia o e-mail com o link.
    Best-effort: falha de e-mail não quebra o cadastro (usuário pode reenviar)."""
    token = secrets.token_urlsafe(32)
    link = f"{settings.FRONTEND_URL}/verificar-email?token={token}"
    try:
        auth_store.save_verification_token(
            token, customer_id=customer_id, email=email,
            expires_at=time.time() + VERIFY_TOKEN_LIFETIME_SECONDS,
        )
        send_mail(
            subject="Confirme seu e-mail — RevisaCar",
            message=(
                "Bem-vindo ao RevisaCar!\n\n"
                "Confirme seu e-mail para ativar todos os recursos da sua conta.\n\n"
                f"Use o link abaixo (válido por 24 horas):\n{link}\n\n"
                "Se não foi você, ignore este e-mail."
            ),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[email],
            fail_silently=False,
        )
    except Exception as exc:
        logger.error("[verify] falha ao emitir verificação para %s: %s", email, exc)


@api_view(["POST"])
@permission_classes([AllowAny])
def verify_email(request):
    token = request.data.get("token", "")
    if not token:
        return Response({"detail": "Token obrigatório"}, status=status.HTTP_400_BAD_REQUEST)

    record = auth_store.get_valid_verification_token(token)
    if not record:
        return Response({"detail": "Link inválido ou expirado. Solicite um novo."},
                        status=status.HTTP_401_UNAUTHORIZED)
    try:
        services.update_customer(record["customer_id"], {"email_verified": True, "updated_at": now_iso()})
        auth_store.mark_verification_token_used(token)
    except Exception as exc:
        return _supabase_err(exc)
    return Response({"detail": "E-mail confirmado com sucesso!"})


@api_view(["POST"])
@permission_classes([AllowAny])
def resend_verification(request):
    email = (request.data.get("email") or "").strip().lower()
    if not email:
        return Response({"detail": "E-mail obrigatório"}, status=status.HTTP_400_BAD_REQUEST)

    if not auth_store.is_allowed(email, "verify", max_attempts=FORGOT_MAX_ATTEMPTS, window_seconds=FORGOT_WINDOW_SECONDS):
        return Response({"detail": "Muitas solicitações. Tente novamente mais tarde."},
                        status=status.HTTP_429_TOO_MANY_REQUESTS)
    auth_store.record_attempt(email, "verify")

    try:
        customer = services.get_customer_by_email(email)
    except Exception:
        customer = None
    # Anti-enumeração: só reenvia se existir e ainda não verificado; resposta sempre igual.
    if customer and not customer.get("email_verified"):
        _issue_email_verification(customer["id"], email)

    return Response({"detail": "Se houver uma conta não verificada, enviamos um novo link."})


@api_view(["POST"])
@permission_classes([AllowAny])
def forgot_password(request):
    s = ForgotPasswordSerializer(data=request.data)
    if not s.is_valid():
        return Response(s.errors, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
    email = s.validated_data["email"]

    # Rate limit por e-mail (evita spam de e-mails e enumeração por timing).
    if not auth_store.is_allowed(email, "forgot", max_attempts=FORGOT_MAX_ATTEMPTS, window_seconds=FORGOT_WINDOW_SECONDS):
        return Response({"detail": "Muitas solicitações. Tente novamente mais tarde."},
                        status=status.HTTP_429_TOO_MANY_REQUESTS)
    auth_store.record_attempt(email, "forgot")

    # Só gera/envia se a conta existir — mas a resposta é SEMPRE a mesma
    # (anti-enumeração: o atacante não descobre se o e-mail está cadastrado).
    try:
        customer = services.get_customer_by_email(email)
    except Exception:
        customer = None

    if customer:
        token = secrets.token_urlsafe(32)
        try:
            auth_store.save_reset_token(
                token,
                customer_id=customer["id"],
                email=email,
                expires_at=time.time() + settings.RESET_TOKEN_LIFETIME_SECONDS,
            )
            _send_reset_email(email, token)
        except Exception as exc:
            logger.error("[reset] falha ao gerar token para %s: %s", email, exc)

    return Response({"detail": "Se o e-mail existir, você receberá as instruções em breve."})


@api_view(["POST"])
@permission_classes([AllowAny])
def reset_password(request):
    token = request.data.get("token", "")
    new_password = request.data.get("new_password", "")
    confirm = request.data.get("new_password_confirm", "")

    if not token or not new_password:
        return Response({"detail": "Token e nova senha são obrigatórios"}, status=status.HTTP_400_BAD_REQUEST)
    if len(new_password) < 8:
        return Response({"detail": "A senha deve ter pelo menos 8 caracteres"}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
    if new_password != confirm:
        return Response({"detail": "As senhas não coincidem"}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    record = auth_store.get_valid_reset_token(token)
    if not record:
        return Response({"detail": "Link inválido ou expirado. Solicite um novo."}, status=status.HTTP_401_UNAUTHORIZED)

    try:
        # Redefinir a senha também mata o PIN de pré-cadastro: a conta passa a
        # ter senha e não pode mais ser acessível por documento + PIN.
        services.update_customer(record["customer_id"], {
            "pwhash": pw_hash(new_password), "updated_at": now_iso(), "pin_hash": None,
        })
        auth_store.mark_reset_token_used(token)
    except Exception as exc:
        return _supabase_err(exc)

    return Response({"detail": "Senha redefinida com sucesso. Faça login com a nova senha."})


# ══════════════════════════════════════════════════════════════════════════════
# PROFILE
# ══════════════════════════════════════════════════════════════════════════════

def profile(request):
    """GET/PUT/PATCH do perfil. Sem decorator @api_view: chamado direto pelo
    customer_me (reempacotar um Request já do DRF estouraria 500 — bug antigo
    que fazia GET /customer/me falhar sempre)."""
    c, err = _require_auth(request)
    if err:
        return err

    try:
        customer = services.get_customer_by_id(c["id"])
    except Exception as exc:
        return _supabase_err(exc)

    if not customer:
        return Response({"detail": "Cliente não encontrado"}, status=status.HTTP_404_NOT_FOUND)

    if request.method == "GET":
        return Response({
            "id": customer["id"],
            "name": customer["name"],
            "email": customer["email"],
            "phone": customer.get("phone", ""),
            "cpf": customer.get("cpf", ""),
            "address": customer.get("address", ""),
            "avatar_url": customer.get("avatar_url"),
            "email_verified": customer.get("email_verified", False),
            "created_at": customer.get("created_at"),
        })

    s = CustomerProfileSerializer(data=request.data, partial=True)
    if not s.is_valid():
        return Response(s.errors, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    try:
        updated = services.update_customer(c["id"], {**s.validated_data, "updated_at": now_iso()})
    except Exception as exc:
        return _supabase_err(exc)

    updated = updated or {}
    # Nunca devolver pwhash (nem outros campos sensíveis) ao cliente.
    return Response({
        "id": updated.get("id"),
        "name": updated.get("name"),
        "email": updated.get("email"),
        "phone": updated.get("phone", ""),
        "cpf": updated.get("cpf", ""),
        "address": updated.get("address", ""),
        "avatar_url": updated.get("avatar_url"),
        "created_at": updated.get("created_at"),
    })


def _delete_account(request):
    """Exclui a conta do cliente autenticado (e dados relacionados por CASCADE).
    Sem decorator @api_view: chamado direto pelo customer_me."""
    c, err = _require_auth(request)
    if err:
        return err
    try:
        services.delete_customer(c["id"])
    except Exception as exc:
        return _supabase_err(exc)
    resp = Response({"detail": "Conta excluída com sucesso"}, status=status.HTTP_200_OK)
    resp.delete_cookie(settings.REFRESH_COOKIE_NAME, path=settings.REFRESH_COOKIE_PATH)
    return resp


@api_view(["DELETE"])
def delete_account(request):
    """DELETE /customer/me (mantido como rota independente, se algo já a referenciar)."""
    return _delete_account(request)


@api_view(["GET", "PUT", "PATCH", "DELETE"])
def customer_me(request):
    """Despacha /customer/me: GET/PUT/PATCH -> profile; DELETE -> exclusão da conta."""
    if request.method == "DELETE":
        return _delete_account(request)
    return profile(request)


@api_view(["POST"])
def change_password(request):
    c, err = _require_auth(request)
    if err:
        return err

    s = ChangePasswordSerializer(data=request.data)
    if not s.is_valid():
        return Response(s.errors, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    try:
        customer = services.get_customer_by_id(c["id"])
    except Exception as exc:
        return _supabase_err(exc)

    # Conta sem senha (veio do pré-cadastro com PIN): a primeira senha não tem
    # "senha atual" para conferir. Com senha, a conferência continua valendo.
    if customer.get("pwhash"):
        if not pw_check(s.validated_data.get("old_password") or "", customer.get("pwhash", "")):
            return Response({"detail": "Senha atual incorreta"}, status=status.HTTP_400_BAD_REQUEST)

    try:
        # Trocar a senha também destrói o PIN de pré-cadastro (se ainda houver):
        # conta com senha não deve ficar acessível por documento + PIN.
        services.update_customer(c["id"], {
            "pwhash": pw_hash(s.validated_data["new_password"]),
            "updated_at": now_iso(),
            "pin_hash": None,
        })
    except Exception as exc:
        return _supabase_err(exc)

    return Response({"detail": "Senha alterada com sucesso"})


# ══════════════════════════════════════════════════════════════════════════════
# DASHBOARD
# ══════════════════════════════════════════════════════════════════════════════

@api_view(["GET"])
def dashboard(request):
    c, err = _require_auth(request)
    if err:
        return err
    try:
        summary = services.get_dashboard_summary(c["id"])
    except Exception as exc:
        return _supabase_err(exc)
    return Response(summary)


# ══════════════════════════════════════════════════════════════════════════════
# VEHICLES
# ══════════════════════════════════════════════════════════════════════════════

@api_view(["GET", "POST"])
def vehicles_list(request):
    c, err = _require_auth(request)
    if err:
        return err

    try:
        if request.method == "GET":
            return Response(services.list_vehicles(c["id"]))

        s = VehicleSerializer(data=request.data)
        if not s.is_valid():
            return Response(s.errors, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        d = s.validated_data
        vid = new_id()
        vehicle = services.create_vehicle({
            "id": vid,
            "customer_id": c["id"],
            "deleted": False,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            **d,
        })
        return Response(vehicle, status=status.HTTP_201_CREATED)
    except Exception as exc:
        return _supabase_err(exc)


@api_view(["GET", "PUT", "PATCH", "DELETE"])
def vehicle_detail(request, vehicle_id: str):
    c, err = _require_auth(request)
    if err:
        return err

    try:
        vehicle = services.get_vehicle(vehicle_id, c["id"])
        if not vehicle:
            return Response({"detail": "Veículo não encontrado"}, status=status.HTTP_404_NOT_FOUND)

        if request.method == "GET":
            return Response(vehicle)

        if request.method == "DELETE":
            services.soft_delete_vehicle(vehicle_id, c["id"])
            return Response({"detail": "Veículo removido"})

        s = VehicleUpdateSerializer(data=request.data, partial=True)
        if not s.is_valid():
            return Response(s.errors, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        updated = services.update_vehicle(vehicle_id, c["id"], {**s.validated_data, "updated_at": now_iso()})
        return Response(updated)
    except Exception as exc:
        return _supabase_err(exc)


# ══════════════════════════════════════════════════════════════════════════════
# VEHICLE HEALTH
# ══════════════════════════════════════════════════════════════════════════════

@api_view(["GET"])
def vehicle_health(request, vehicle_id: str):
    """GET /api/customer/vehicles/<id>/health — computed from maintenance reminders."""
    c, err = _require_auth(request)
    if err:
        return err

    try:
        health = services.get_vehicle_health(vehicle_id, c["id"])
    except Exception as exc:
        return _supabase_err(exc)

    if health is None:
        return Response({"detail": "Veículo não encontrado"}, status=status.HTTP_404_NOT_FOUND)

    return Response(health)


# ══════════════════════════════════════════════════════════════════════════════
# QR CODE
# ══════════════════════════════════════════════════════════════════════════════

@api_view(["GET"])
def vehicle_qr(request, vehicle_id: str):
    """GET /api/customer/vehicles/<id>/qr — returns active QR or creates one."""
    c, err = _require_auth(request)
    if err:
        return err

    vehicle = services.get_vehicle(vehicle_id, c["id"])
    if not vehicle:
        return Response({"detail": "Veículo não encontrado"}, status=status.HTTP_404_NOT_FOUND)

    try:
        qr = services.get_or_create_qr(vehicle_id, c["id"])
    except Exception as exc:
        return _supabase_err(exc)

    return Response(qr)


@api_view(["POST"])
def vehicle_qr_refresh(request, vehicle_id: str):
    """POST /api/customer/vehicles/<id>/qr — force-creates a new QR link."""
    c, err = _require_auth(request)
    if err:
        return err

    vehicle = services.get_vehicle(vehicle_id, c["id"])
    if not vehicle:
        return Response({"detail": "Veículo não encontrado"}, status=status.HTTP_404_NOT_FOUND)

    try:
        qr = services.create_qr_link(vehicle_id, c["id"])
    except Exception as exc:
        return _supabase_err(exc)

    return Response(qr, status=status.HTTP_201_CREATED)


@api_view(["GET"])
@permission_classes([AllowAny])
def qr_resolve(request, uuid_str: str):
    """GET /api/qr/<uuid> — public endpoint for mechanic to resolve QR (no PII)."""
    try:
        result = services.resolve_qr_uuid(uuid_str)
    except Exception as exc:
        return _supabase_err(exc)

    if not result:
        return Response({"detail": "QR Code inválido ou expirado"}, status=status.HTTP_404_NOT_FOUND)

    vehicle = result.get("customer_vehicles", {})
    return Response({
        "uuid": result["uuid"],
        "vehicle": {
            "brand": vehicle.get("brand"),
            "model": vehicle.get("model"),
            "year": vehicle.get("year"),
            "plate": vehicle.get("plate"),
            "color": vehicle.get("color"),
            "fuel_type": vehicle.get("fuel_type"),
        },
        "expires_at": result.get("expires_at"),
    })


# ══════════════════════════════════════════════════════════════════════════════
# DOCUMENTS
# ══════════════════════════════════════════════════════════════════════════════

@api_view(["GET", "POST"])
def documents_list(request):
    """GET/POST /api/customer/documents"""
    c, err = _require_auth(request)
    if err:
        return err

    if request.method == "GET":
        vehicle_id = request.query_params.get("vehicle_id")
        try:
            docs = services.list_documents(c["id"], vehicle_id=vehicle_id)
        except Exception as exc:
            return _supabase_err(exc)
        return Response(docs)

    # POST — upload document
    s = DocumentCreateSerializer(data=request.data)
    if not s.is_valid():
        return Response(s.errors, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    d = s.validated_data
    file_obj = request.FILES.get("file")

    file_url = ""
    file_name = d.get("file_name", "")
    file_size_kb = None

    if file_obj:
        file_bytes = file_obj.read()
        file_size_kb = len(file_bytes) // 1024
        file_name = file_obj.name
        bucket = settings.STORAGE_PREFIX
        path = f"{c['id']}/{d['vehicle_id']}/{new_id()}_{file_name}"
        try:
            file_url = services.upload_document_file(bucket, path, file_bytes, file_obj.content_type)
        except Exception as exc:
            return Response({"detail": f"Erro no upload: {exc}"}, status=status.HTTP_502_BAD_GATEWAY)

    doc_data = {
        "id": new_id(),
        "customer_id": c["id"],
        "vehicle_id": d["vehicle_id"],
        "vehicle_label": d.get("vehicle_label", ""),
        "type": d["type"],
        "title": d["title"],
        "file_url": file_url,
        "file_name": file_name,
        "file_size_kb": file_size_kb,
        "expiry_date": str(d["expiry_date"]) if d.get("expiry_date") else None,
        "notes": d.get("notes", ""),
        "created_at": now_iso(),
    }

    try:
        doc = services.create_document(doc_data)
    except Exception as exc:
        return _supabase_err(exc)

    return Response(doc, status=status.HTTP_201_CREATED)


@api_view(["GET", "DELETE"])
def document_detail(request, doc_id: str):
    """GET/DELETE /api/customer/documents/<id>"""
    c, err = _require_auth(request)
    if err:
        return err

    try:
        doc = services.get_document(doc_id, c["id"])
        if not doc:
            return Response({"detail": "Documento não encontrado"}, status=status.HTTP_404_NOT_FOUND)

        if request.method == "GET":
            return Response(doc)

        services.delete_document(doc_id, c["id"])
        return Response({"detail": "Documento removido"})
    except Exception as exc:
        return _supabase_err(exc)


# ══════════════════════════════════════════════════════════════════════════════
# APPOINTMENTS
# ══════════════════════════════════════════════════════════════════════════════

@api_view(["GET", "POST"])
def appointments_list(request):
    c, err = _require_auth(request)
    if err:
        return err

    try:
        if request.method == "GET":
            status_filter = request.query_params.get("status")
            return Response(services.list_appointments(c["id"], status=status_filter))

        s = AppointmentCreateSerializer(data=request.data)
        if not s.is_valid():
            return Response(s.errors, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        d = s.validated_data
        vehicle = services.get_vehicle(d["vehicle_id"], c["id"])
        if not vehicle:
            return Response({"detail": "Veículo não encontrado"}, status=status.HTTP_400_BAD_REQUEST)

        oficina_doc, erro = services.resolver_oficina(c["id"], (d.get("oficina_doc") or "").strip() or None)
        if erro:
            return Response({"oficina_doc": erro}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        appt = services.create_appointment({
            "id": new_id(),
            "customer_id": c["id"],
            "vehicle_id": d["vehicle_id"],
            "vehicle_label": f"{vehicle['brand']} {vehicle['model']} {vehicle['year']} — {vehicle['plate']}",
            "service_type": d["service_type"],
            "service_description": d.get("service_description", ""),
            "date": str(d["date"]),
            "time_slot": str(d["time_slot"]),
            "status": "pendente",
            "oficina_doc": oficina_doc,
            "notes": d.get("notes", ""),
            "created_at": now_iso(),
            "updated_at": now_iso(),
        })
        return Response(appt, status=status.HTTP_201_CREATED)
    except Exception as exc:
        return _supabase_err(exc)


@api_view(["GET", "DELETE"])
def appointment_detail(request, appointment_id: str):
    c, err = _require_auth(request)
    if err:
        return err

    try:
        appt = services.get_appointment(appointment_id, c["id"])
        if not appt:
            return Response({"detail": "Agendamento não encontrado"}, status=status.HTTP_404_NOT_FOUND)

        if request.method == "GET":
            return Response(appt)

        cancelled = services.cancel_appointment(appointment_id, c["id"])
        if not cancelled:
            return Response({"detail": "Não foi possível cancelar"}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"detail": "Agendamento cancelado"})
    except Exception as exc:
        return _supabase_err(exc)


# ══════════════════════════════════════════════════════════════════════════════
# AVAILABILITY
# ══════════════════════════════════════════════════════════════════════════════

@api_view(["GET"])
@permission_classes([AllowAny])
def available_days(request):
    year = int(request.query_params.get("year", datetime.today().year))
    month = int(request.query_params.get("month", datetime.today().month))
    try:
        slots = services.get_available_slots(year, month, request.query_params.get("oficina_doc") or None)
    except Exception as exc:
        return _supabase_err(exc)
    available_dates = sorted({s["date"] for s in slots})
    return Response({"year": year, "month": month, "available_dates": available_dates})


@api_view(["GET"])
@permission_classes([AllowAny])
def available_times(request):
    date_str = request.query_params.get("date")
    if not date_str:
        return Response({"detail": "Parâmetro date obrigatório"}, status=status.HTTP_400_BAD_REQUEST)
    try:
        slots = services.get_available_times(date_str, request.query_params.get("oficina_doc") or None)
    except Exception as exc:
        return _supabase_err(exc)
    return Response({"date": date_str, "times": [s["time_slot"] for s in slots]})


# ══════════════════════════════════════════════════════════════════════════════
# OFICINAS (carteira) e ORÇAMENTOS DA OFICINA
# ══════════════════════════════════════════════════════════════════════════════

@api_view(["GET"])
def oficinas_list(request):
    """Oficinas em que o cliente está vinculado."""
    c, err = _require_auth(request)
    if err:
        return err
    try:
        return Response(services.list_oficinas(c["id"]))
    except Exception as exc:
        return _supabase_err(exc)


@api_view(["POST"])
def oficina_convite(request):
    """Entra na carteira de uma oficina com o código do convite (QR/link que ela entrega).
    Escanear o convite é o consentimento do cliente para a oficina vê-lo na carteira dela."""
    c, err = _require_auth(request)
    if err:
        return err
    s = ConviteUsarSerializer(data=request.data)
    if not s.is_valid():
        return Response(s.errors, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
    try:
        res = services.usar_convite(s.validated_data["codigo"], c["id"])
    except Exception as exc:
        return _supabase_err(exc)
    if not res.get("ok"):
        # Mesma resposta para qualquer falha de convite (inexistente, expirado...): sem pistas sobre quais códigos existem
        codigo = res.get("codigo")
        http = status.HTTP_403_FORBIDDEN if codigo == "vinculo_bloqueado" else status.HTTP_400_BAD_REQUEST
        return Response({"detail": res.get("mensagem") or "Convite inválido.", "codigo": codigo}, status=http)
    return Response(res, status=status.HTTP_201_CREATED if res.get("novo") else status.HTTP_200_OK)


@api_view(["GET"])
def orcamentos_list(request):
    """Orçamentos que as oficinas enviaram para as OS do cliente (somente leitura)."""
    c, err = _require_auth(request)
    if err:
        return err
    try:
        return Response(services.list_orcamentos(c["id"], request.query_params.get("status")))
    except Exception as exc:
        return _supabase_err(exc)


@api_view(["GET"])
def orcamento_detail(request, orcamento_id: str):
    c, err = _require_auth(request)
    if err:
        return err
    try:
        o = services.get_orcamento(orcamento_id, c["id"])
    except Exception as exc:
        return _supabase_err(exc)
    if not o:
        return Response({"detail": "Orçamento não encontrado"}, status=status.HTTP_404_NOT_FOUND)
    return Response(o)


# ══════════════════════════════════════════════════════════════════════════════
# ESTIMATES
# ══════════════════════════════════════════════════════════════════════════════

@api_view(["GET"])
def estimates_list(request):
    c, err = _require_auth(request)
    if err:
        return err
    try:
        status_filter = request.query_params.get("status")
        return Response(services.list_estimates(c["id"], status=status_filter))
    except Exception as exc:
        return _supabase_err(exc)


@api_view(["GET", "POST"])
def estimate_detail(request, estimate_id: str):
    c, err = _require_auth(request)
    if err:
        return err

    try:
        estimate = services.get_estimate(estimate_id, c["id"])
        if not estimate:
            return Response({"detail": "Orçamento não encontrado"}, status=status.HTTP_404_NOT_FOUND)

        if request.method == "GET":
            return Response(estimate)

        s = EstimateActionSerializer(data=request.data)
        if not s.is_valid():
            return Response(s.errors, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        if estimate.get("status") != "pendente":
            return Response({"detail": "Orçamento não está pendente"}, status=status.HTTP_400_BAD_REQUEST)

        new_status = "aprovado" if s.validated_data["action"] == "aprovar" else "rejeitado"
        updated = services.update_estimate_status(
            estimate_id, c["id"], new_status, s.validated_data.get("comment", "")
        )
        return Response(updated)
    except Exception as exc:
        return _supabase_err(exc)


# ══════════════════════════════════════════════════════════════════════════════
# SERVICE HISTORY
# ══════════════════════════════════════════════════════════════════════════════

@api_view(["GET"])
def history_list(request):
    c, err = _require_auth(request)
    if err:
        return err
    try:
        vehicle_id = request.query_params.get("vehicle_id")
        return Response(services.list_service_history(c["id"], vehicle_id=vehicle_id))
    except Exception as exc:
        return _supabase_err(exc)


@api_view(["GET"])
def history_detail(request, history_id: str):
    c, err = _require_auth(request)
    if err:
        return err
    try:
        item = services.get_service_history_item(history_id, c["id"])
        if not item:
            return Response({"detail": "Serviço não encontrado"}, status=status.HTTP_404_NOT_FOUND)
        return Response(item)
    except Exception as exc:
        return _supabase_err(exc)


# ══════════════════════════════════════════════════════════════════════════════
# NOTIFICATIONS
# ══════════════════════════════════════════════════════════════════════════════

@api_view(["GET"])
def notifications_list(request):
    c, err = _require_auth(request)
    if err:
        return err
    try:
        unread_only = request.query_params.get("unread", "false").lower() == "true"
        return Response(services.list_notifications(c["id"], unread_only=unread_only))
    except Exception as exc:
        return _supabase_err(exc)


@api_view(["POST"])
def notification_read(request, notification_id: str):
    c, err = _require_auth(request)
    if err:
        return err
    try:
        services.mark_notification_read(notification_id, c["id"])
    except Exception as exc:
        return _supabase_err(exc)
    return Response({"detail": "Marcada como lida"})


@api_view(["POST"])
def notifications_read_all(request):
    c, err = _require_auth(request)
    if err:
        return err
    try:
        services.mark_all_notifications_read(c["id"])
    except Exception as exc:
        return _supabase_err(exc)
    return Response({"detail": "Todas marcadas como lidas"})


# ══════════════════════════════════════════════════════════════════════════════
# REMINDERS
# ══════════════════════════════════════════════════════════════════════════════

@api_view(["GET"])
def reminders_list(request):
    c, err = _require_auth(request)
    if err:
        return err
    try:
        return Response(services.list_reminders(c["id"]))
    except Exception as exc:
        return _supabase_err(exc)
