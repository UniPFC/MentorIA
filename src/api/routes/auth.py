import ipaddress
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from config.logger import logger
from config.settings import settings
from shared.database.models.user import User, UserLevel
from shared.database.session import get_db
from shared.qdrant.client import QdrantManager
from src.api.dependencies import (
    get_current_active_user,
    get_current_active_user_no_terms_check,
    get_user_repo,
    security,
)
from src.api.schemas.auth import (
    AccountDeletionRequest,
    Disable2FARequest,
    Enable2FARequest,
    Login2FARequest,
    LogoutResponse,
    PasswordResetConfirm,
    PasswordResetRequest,
    Setup2FAResponse,
    Token,
    TokenRefresh,
    TokenVerifyResponse,
    UserLogin,
    UserRegister,
    UserResponse,
    VerifyEmailRequest,
)
from src.repositories.user import UserRepository
from src.services.auth import auth_service
from src.services.email_service import email_service
from src.services.rate_limiter import rate_limiter
from src.services.security_cache import security_cache

router = APIRouter()


def get_frontend_url(request: Request | None) -> str:
    """
    Determina a URL base do frontend a partir da requisição HTTP.
    Prioriza Origin e Referer (enviados pelo browser via tunnel/proxy),
    depois X-Forwarded-Host, e como fallback usa settings.FRONTEND_URL.
    """
    if not request:
        return getattr(settings, "FRONTEND_URL", "http://localhost:3000").rstrip("/")

    origin = request.headers.get("origin")
    if origin and origin != "null":
        return origin.rstrip("/")

    referer = request.headers.get("referer")
    if referer:
        from urllib.parse import urlparse

        parsed = urlparse(referer)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")

    x_forwarded_host = request.headers.get("x-forwarded-host")
    if x_forwarded_host:
        host = x_forwarded_host.split(",")[0].strip()
        proto = request.headers.get("x-forwarded-proto", "https").split(",")[0].strip()
        return f"{proto}://{host}".rstrip("/")

    return getattr(settings, "FRONTEND_URL", "http://localhost:3000").rstrip("/")


@router.post(
    "/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED
)
async def register_user(
    request: Request,
    user_data: UserRegister,
    user_repo: UserRepository = Depends(get_user_repo),
    db: Session = Depends(get_db),
):
    """
    Registra um novo usuário
    """

    # Obfuscar enumeração retornando a mesma mensagem genérica
    generic_error_msg = "Não foi possível realizar o cadastro. O nome de usuário ou email já estão em uso."

    # Verificar se username já existe
    existing_user = user_repo.get_by_username(user_data.username)
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=generic_error_msg
        )

    # Verificar se email já existe (usando busca criptografada)
    existing_email = user_repo.get_by_email(user_data.email)
    if existing_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=generic_error_msg
        )

    # Criar novo usuário com email criptografado
    hashed_password = auth_service.get_password_hash(user_data.password)
    new_user = User(
        username=user_data.username,
        email=user_data.email,
        password_hash=hashed_password,
        level=UserLevel.LEVEL_01,
        token_budget=settings.TOKEN_BUDGET_LEVEL_01,
        accepted_terms_version=settings.TERMS_VERSION,
        accepted_terms_at=datetime.now(UTC),
    )

    user_repo.create(new_user)

    # Gerar e enviar token de verificação
    verify_token = email_service.generate_reset_token()
    expires_at = datetime.now(UTC) + timedelta(hours=24)
    user_repo.create_email_verification_token(new_user.id, verify_token, expires_at)

    frontend_url = get_frontend_url(request)
    email_sent = email_service.send_verification_email(
        new_user.email, new_user.username, verify_token, frontend_url=frontend_url
    )
    if not email_sent:
        logger.warning(f"Failed to send verification email to {new_user.email}")

    logger.info(f"User registered successfully: {new_user.username}")
    return new_user


@router.post("/login", response_model=Token)
async def login(
    user_credentials: UserLogin,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> Token | JSONResponse:
    """
    Autentica usuário e retorna tokens JWT
    """
    # Obter informações da requisição
    client_ip = _get_client_ip(request) or "unknown"
    user_agent = request.headers.get("User-Agent", "")

    # Verificar se IP está bloqueado pelo cache de segurança
    ip_blocked, ip_block_reason = security_cache.should_block_ip(client_ip)
    if ip_blocked:
        security_cache.record_login_attempt(
            user_credentials.email,
            client_ip,
            user_agent,
            False,
            ip_block_reason,
            "HIGH",
            [ip_block_reason or "Unknown reason"],
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="IP temporariamente bloqueado por atividades suspeitas.",
            headers={"Retry-After": "300"},
        )

    # Detectar anomalias antes da autenticação
    anomaly_result = security_cache.detect_anomalies(
        user_credentials.email, client_ip, user_agent
    )

    # Se detectar anomalias críticas ou rate limit, bloquear
    if anomaly_result["risk_score"] in ["CRITICAL", "HIGH"]:
        security_cache.record_login_attempt(
            user_credentials.email,
            client_ip,
            user_agent,
            False,
            "Security anomaly detected",
            anomaly_result["risk_score"],
            anomaly_result["anomalies"],
        )

        # Se for CRITICAL, bloquear imediatamente
        if anomaly_result["risk_score"] == "CRITICAL":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Acesso bloqueado por motivos de segurança.",
                headers={"X-Security-Block": "anomaly_detection"},
            )

        # Se for HIGH, dar rate limit
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Muitas tentativas suspeitas. Tente novamente mais tarde.",
            headers={"Retry-After": "300"},
        )

    user_repo = UserRepository(db)

    user = auth_service.authenticate_user(
        user_repo, user_credentials.email, user_credentials.password
    )

    if not user:
        # Registrar tentativa falha com anomalias
        security_cache.record_login_attempt(
            user_credentials.email,
            client_ip,
            user_agent,
            False,
            "Email ou senha incorretos",
            anomaly_result["risk_score"],
            anomaly_result["anomalies"],
        )

        # Verificar se agora tem anomalia pós-falha
        post_failure_anomaly = security_cache.detect_anomalies(
            user_credentials.email, client_ip, user_agent
        )
        if post_failure_anomaly["risk_score"] in ["CRITICAL", "HIGH"]:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Número excessivo de tentativas. Tente novamente mais tarde.",
                headers={"Retry-After": "300"},
            )

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Email ou senha incorretos",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Login bem-sucedido - registrar com anomalias
    security_cache.record_login_attempt(
        user_credentials.email,
        client_ip,
        user_agent,
        True,
        None,
        anomaly_result["risk_score"],
        anomaly_result["anomalies"],
    )

    # Verificar se precisa de reset de senha
    if auth_service.needs_password_reset(user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sua senha precisa ser redefinida. Entre em contato com o administrador.",
            headers={"WWW-Authenticate": "Bearer", "X-Password-Reset-Required": "true"},
        )

    # Atualizar último login
    from datetime import datetime

    user.last_login = datetime.now(UTC)
    user_repo.update(user)

    # Verificar se o 2FA está habilitado
    if getattr(user, "two_factor_enabled", False):
        temp_token = auth_service.create_temp_2fa_token(user)
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={"requires_2fa": True, "temp_token": temp_token},
        )

    tokens = auth_service.create_user_tokens(user, user_repo)

    logger.info(f"User logged in successfully: {user.username} from {client_ip}")

    # Limpar cache antigo periodicamente
    security_cache.cleanup_old_data()

    secure_cookie = settings.SECURE_COOKIES
    max_age_auth = tokens["expires_in"] if user_credentials.remember_me else None
    expires_auth = (
        datetime.now(UTC) + timedelta(seconds=max_age_auth) if max_age_auth else None
    )

    response.set_cookie(
        key="authToken",
        value=tokens["access_token"],
        httponly=True,
        secure=secure_cookie,
        samesite="lax",
        path="/",
        max_age=max_age_auth,
        expires=expires_auth,
    )
    if "refresh_token" in tokens and tokens["refresh_token"]:
        max_age_refresh = 30 * 24 * 60 * 60 if user_credentials.remember_me else None
        expires_refresh = (
            datetime.now(UTC) + timedelta(seconds=max_age_refresh)
            if max_age_refresh
            else None
        )
        response.set_cookie(
            key="refreshToken",
            value=tokens["refresh_token"],
            httponly=True,
            secure=secure_cookie,
            samesite="lax",
            path="/",
            max_age=max_age_refresh,
            expires=expires_refresh,
        )

    return Token(**tokens)


def _is_trusted_proxy(ip_str: str | None) -> bool:
    """Verifica se o IP pertence a uma rede ou proxy confiável."""
    if not ip_str:
        return False

    try:
        ip_obj = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False

    for entry in settings.TRUSTED_PROXIES:
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            continue
        if (
            isinstance(ip_obj, ipaddress.IPv4Address)
            and isinstance(network, ipaddress.IPv4Network)
            and ip_obj in network
        ) or (
            isinstance(ip_obj, ipaddress.IPv6Address)
            and isinstance(network, ipaddress.IPv6Network)
            and ip_obj in network
        ):
            return True

    return False


def _get_client_ip(request: Request) -> str:
    """
    Obtém o IP real do cliente confiando em cabeçalhos de proxy apenas
    quando a conexão direta parte de um proxy confiável.
    """
    direct_ip: str | None = None
    if hasattr(request, "client") and request.client:
        host = getattr(request.client, "host", None)
        if isinstance(host, str) and host.strip():
            direct_ip = host.strip()

    if direct_ip and _is_trusted_proxy(direct_ip):
        # Prioriza CF-Connecting-IP quando atrás do Cloudflare Tunnel
        cf_ip = request.headers.get("CF-Connecting-IP")
        if cf_ip and cf_ip.strip():
            return cf_ip.strip()

        # Lê X-Forwarded-For da direita para a esquerda, ignorando proxies confiáveis
        forwarded_for = request.headers.get("X-Forwarded-For")
        if forwarded_for:
            hops = [ip.strip() for ip in forwarded_for.split(",") if ip.strip()]
            for hop in reversed(hops):
                if not _is_trusted_proxy(hop):
                    return hop
            if hops:
                return hops[-1]

        real_ip = request.headers.get("X-Real-IP")
        if real_ip and real_ip.strip():
            return real_ip.strip()

    return direct_ip or "unknown"


@router.post("/refresh", response_model=Token)
async def refresh_token(
    request: Request,
    response: Response,
    token_data: TokenRefresh | None = None,
    user_repo: UserRepository = Depends(get_user_repo),
):
    """
    Atualiza o token de acesso usando refresh token
    """
    token_val = None
    if token_data:
        token_val = token_data.refresh_token
    if not token_val:
        token_val = request.cookies.get("refreshToken")

    if not token_val:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token não fornecido",
            headers={"WWW-Authenticate": "Bearer"},
        )

    new_tokens = auth_service.refresh_access_token(token_val, user_repo)
    if not new_tokens:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token inválido ou expirado",
            headers={"WWW-Authenticate": "Bearer"},
        )

    logger.info("Access token refreshed successfully")

    secure_cookie = settings.SECURE_COOKIES
    expires_auth = datetime.now(UTC) + timedelta(seconds=new_tokens["expires_in"])

    response.set_cookie(
        key="authToken",
        value=new_tokens["access_token"],
        httponly=True,
        secure=secure_cookie,
        samesite="lax",
        path="/",
        max_age=new_tokens["expires_in"],
        expires=expires_auth,
    )
    if "refresh_token" in new_tokens and new_tokens["refresh_token"]:
        refresh_max_age = 30 * 24 * 60 * 60
        expires_refresh = datetime.now(UTC) + timedelta(seconds=refresh_max_age)
        response.set_cookie(
            key="refreshToken",
            value=new_tokens["refresh_token"],
            httponly=True,
            secure=secure_cookie,
            samesite="lax",
            path="/",
            max_age=refresh_max_age,  # 30 days
            expires=expires_refresh,
        )

    return {
        "access_token": new_tokens["access_token"],
        "refresh_token": new_tokens["refresh_token"],  # Novo refresh token (rotation)
        "token_type": new_tokens["token_type"],
        "expires_in": new_tokens["expires_in"],
    }


@router.post("/logout", response_model=LogoutResponse)
async def logout(
    request: Request,
    response: Response,
    credentials: HTTPAuthorizationCredentials = Depends(security),
    current_user: User = Depends(get_current_active_user_no_terms_check),
    user_repo: UserRepository = Depends(get_user_repo),
):
    """
    Realiza logout do usuário invalidando o token e refresh tokens no banco de dados
    """
    token = None
    if credentials:
        token = credentials.credentials
    if not token:
        token = request.cookies.get("authToken")

    if token:
        user_repo.invalidate_token(token)
    user_repo.invalidate_refresh_tokens(current_user.id)

    # Invalidar todos os tokens do usuário (access e refresh)
    user_repo.invalidate_all_user_tokens(current_user.id)

    # Limpar cookies
    response.delete_cookie(
        key="authToken", httponly=True, samesite="lax", secure=settings.SECURE_COOKIES
    )
    response.delete_cookie(
        key="refreshToken",
        httponly=True,
        samesite="lax",
        secure=settings.SECURE_COOKIES,
    )

    logger.info(f"User logged out and all tokens invalidated: {current_user.username}")
    return {"message": "Logout realizado com sucesso", "success": True}


@router.get("/me", response_model=UserResponse)
async def get_current_user_info(
    current_user: User = Depends(get_current_active_user_no_terms_check),
):
    """
    Obtém informações do usuário atual incluindo budget de tokens
    """
    return current_user


@router.post("/verify-token", response_model=TokenVerifyResponse)
async def verify_token(
    current_user: User = Depends(get_current_active_user_no_terms_check),
):
    """
    Verifica se o token é válido
    """
    return {
        "valid": True,
        "user_id": current_user.id,
        "username": current_user.username,
    }


@router.post("/accept-terms")
async def accept_terms(
    current_user: User = Depends(get_current_active_user_no_terms_check),
    user_repo: UserRepository = Depends(get_user_repo),
):
    """
    Aceita a versão atual dos termos de uso.
    """
    current_user.accepted_terms_version = settings.TERMS_VERSION
    current_user.accepted_terms_at = datetime.now(UTC)
    user_repo.db.commit()
    return {"success": True, "accepted_version": settings.TERMS_VERSION}


@router.post("/forgot-password")
async def forgot_password(
    http_request: Request,
    request: PasswordResetRequest,
    user_repo: UserRepository = Depends(get_user_repo),
):
    """
    Solicita reset de senha via email
    """

    # Buscar usuário por email
    user = user_repo.get_by_email(request.email)
    if not user:
        # Por segurança, não revelamos se o email existe ou não
        logger.info(f"Password reset requested for non-existent email: {request.email}")
        return {
            "message": "Se o email estiver cadastrado, você receberá instruções para resetar sua senha",
            "success": True,
        }

    notification_sent = email_service.send_password_reset_notification(
        user.email, user.username
    )
    if not notification_sent:
        logger.warning(
            f"Failed to send password reset notification to user: {user.username}"
        )

    # Gerar token de reset
    reset_token = email_service.generate_reset_token()
    expires_at = datetime.now(UTC) + timedelta(
        minutes=settings.PASSWORD_RESET_TOKEN_EXPIRE_MINUTES
    )

    # Salvar token no banco
    user_repo.create_password_reset_token(user.id, reset_token, expires_at)

    # Enviar email
    frontend_url = get_frontend_url(http_request)
    email_sent = email_service.send_password_reset_email(
        user.email, user.username, reset_token, frontend_url=frontend_url
    )

    if email_sent:
        logger.info(f"Password reset email sent to user: {user.username}")
        return {
            "message": "Se o email estiver cadastrado, você receberá instruções para resetar sua senha",
            "success": True,
        }
    else:
        logger.error(f"Failed to send password reset email to user: {user.username}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Falha ao enviar email de reset de senha. Tente novamente mais tarde.",
        )


@router.post("/confirm-reset-password")
async def confirm_reset_password(
    request: PasswordResetConfirm, user_repo: UserRepository = Depends(get_user_repo)
):
    """
    Confirma o reset de senha usando o token recebido por email
    """

    # Validar token
    reset_token_data = user_repo.get_password_reset_token(request.token)
    if not reset_token_data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Token inválido ou expirado"
        )

    # Buscar usuário
    user = user_repo.get_by_id(reset_token_data.user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Usuário não encontrado"
        )

    # Atualizar senha
    user.password_hash = auth_service.get_password_hash(request.new_password)
    user_repo.update(user)

    # Invalidar token
    user_repo.invalidate_password_reset_token(request.token)

    # Enviar email de confirmação
    email_service.send_password_changed_email(user.email, user.username)

    logger.info(f"Password reset confirmed for user: {user.username}")
    return {"message": "Senha alterada com sucesso", "success": True}


@router.post("/verify-email")
async def verify_email(
    request: VerifyEmailRequest, user_repo: UserRepository = Depends(get_user_repo)
):
    """
    Verifica o email do usuário a partir do token
    """
    token_data = user_repo.get_email_verification_token(request.token)
    if not token_data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Token inválido ou expirado"
        )

    user = user_repo.get_by_id(token_data.user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Usuário não encontrado"
        )

    if user.email_verified:
        return {"message": "Email já verificado", "success": True}

    user.email_verified = True
    user_repo.update(user)
    user_repo.invalidate_email_verification_token(request.token)

    logger.info(f"Email verified for user: {user.username}")
    return {"message": "Email verificado com sucesso", "success": True}


@router.post("/send-verification-email")
async def send_verification_email(
    request: Request,
    current_user: User = Depends(get_current_active_user),
    user_repo: UserRepository = Depends(get_user_repo),
):
    """
    Reenvia o email de verificação para o usuário logado
    """
    if current_user.email_verified:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Email já está verificado"
        )

    verify_token = email_service.generate_reset_token()
    expires_at = datetime.now(UTC) + timedelta(hours=24)
    user_repo.create_email_verification_token(current_user.id, verify_token, expires_at)

    frontend_url = get_frontend_url(request)
    email_sent = email_service.send_verification_email(
        current_user.email,
        current_user.username,
        verify_token,
        frontend_url=frontend_url,
    )

    if email_sent:
        logger.info(f"Verification email resent to user: {current_user.username}")
        return {"message": "Email de verificação enviado com sucesso", "success": True}
    else:
        logger.error(
            f"Failed to resend verification email to user: {current_user.username}"
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Falha ao enviar email. Tente novamente mais tarde.",
        )


@router.post("/login/2fa", response_model=Token)
async def login_2fa(
    request_data: Login2FARequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> Token:
    """
    Valida o código 2FA e completa o login
    """
    user_repo = UserRepository(db)

    # 1. Verificar o temp_token
    payload = auth_service.verify_token(request_data.temp_token, "temp_2fa")
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token temporário inválido ou expirado. Faça login novamente.",
        )
    try:
        user_id = uuid.UUID(payload["sub"])
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token temporário inválido ou expirado. Faça login novamente.",
        )

    user = user_repo.get_by_id(user_id)
    if not user or not getattr(user, "two_factor_enabled", False):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="2FA não está habilitado para este usuário.",
        )

    rate_limit_key = f"2fa:{user.id}"
    allowed, remaining_minutes = rate_limiter.check_attempt(rate_limit_key)
    if not allowed:
        retry_after = (remaining_minutes or settings.LOGIN_BLOCK_MINUTES) * 60
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Muitas tentativas de código 2FA inválidas. Tente novamente mais tarde.",
            headers={"Retry-After": str(retry_after)},
        )

    # 2. Verificar o código 2FA
    if not auth_service.verify_2fa_code(user.two_factor_secret, request_data.code):
        rate_limiter.record_attempt(rate_limit_key)
        allowed_after, remaining_after = rate_limiter.check_attempt(rate_limit_key)
        if not allowed_after:
            retry_after = (remaining_after or settings.LOGIN_BLOCK_MINUTES) * 60
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Número excessivo de tentativas de 2FA. Tente novamente mais tarde.",
                headers={"Retry-After": str(retry_after)},
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Código 2FA inválido."
        )

    rate_limiter.record_success(rate_limit_key)

    # 3. Login bem-sucedido
    client_ip = _get_client_ip(request) or "unknown"
    user.last_login = datetime.now(UTC)
    user_repo.update(user)

    tokens = auth_service.create_user_tokens(user, user_repo)
    logger.info(
        f"User logged in successfully with 2FA: {user.username} from {client_ip}"
    )

    secure_cookie = settings.SECURE_COOKIES
    max_age_auth = tokens["expires_in"] if request_data.remember_me else None
    expires_auth = (
        datetime.now(UTC) + timedelta(seconds=max_age_auth) if max_age_auth else None
    )

    response.set_cookie(
        key="authToken",
        value=tokens["access_token"],
        httponly=True,
        secure=secure_cookie,
        samesite="lax",
        path="/",
        max_age=max_age_auth,
        expires=expires_auth,
    )
    if "refresh_token" in tokens and tokens["refresh_token"]:
        max_age_refresh = 30 * 24 * 60 * 60 if request_data.remember_me else None
        expires_refresh = (
            datetime.now(UTC) + timedelta(seconds=max_age_refresh)
            if max_age_refresh
            else None
        )
        response.set_cookie(
            key="refreshToken",
            value=tokens["refresh_token"],
            httponly=True,
            secure=secure_cookie,
            samesite="lax",
            path="/",
            max_age=max_age_refresh,
            expires=expires_refresh,
        )

    return Token(**tokens)


@router.post("/2fa/setup", response_model=Setup2FAResponse)
async def setup_2fa(
    current_user: User = Depends(get_current_active_user),
) -> Setup2FAResponse:
    """
    Gera um novo segredo 2FA e retorna o QR Code (não salva ainda)
    """
    secret = auth_service.generate_2fa_secret()
    uri = auth_service.get_2fa_uri(secret, current_user.email)
    qr_code_base64 = auth_service.generate_qr_code_base64(uri)

    return Setup2FAResponse(secret=secret, qr_code_base64=qr_code_base64)


@router.post("/2fa/enable")
async def enable_2fa(
    request: Enable2FARequest,
    current_user: User = Depends(get_current_active_user),
    user_repo: UserRepository = Depends(get_user_repo),
) -> dict[str, Any]:
    """
    Valida o código de teste e habilita o 2FA para o usuário
    """
    if getattr(current_user, "two_factor_enabled", False):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="2FA já está habilitado."
        )

    if not auth_service.verify_2fa_code(request.secret, request.code):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Código 2FA inválido. Tente novamente.",
        )

    current_user.two_factor_secret = request.secret
    current_user.two_factor_enabled = True
    user_repo.update(current_user)

    logger.info(f"2FA enabled for user: {current_user.username}")
    return {
        "message": "Autenticação em duas etapas habilitada com sucesso.",
        "success": True,
    }


@router.post("/2fa/disable")
async def disable_2fa(
    request: Disable2FARequest,
    current_user: User = Depends(get_current_active_user),
    user_repo: UserRepository = Depends(get_user_repo),
) -> dict[str, Any]:
    """
    Desabilita o 2FA mediante confirmação do código atual
    """
    if not getattr(current_user, "two_factor_enabled", False):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="2FA já está desabilitado."
        )

    if not auth_service.verify_2fa_code(current_user.two_factor_secret, request.code):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Código 2FA inválido."
        )

    current_user.two_factor_secret = None
    current_user.two_factor_enabled = False
    user_repo.update(current_user)

    logger.info(f"2FA disabled for user: {current_user.username}")
    return {
        "message": "Autenticação em duas etapas desabilitada com sucesso.",
        "success": True,
    }


@router.post("/2fa/dismiss-reminder")
async def dismiss_2fa_reminder(
    current_user: User = Depends(get_current_active_user),
    user_repo: UserRepository = Depends(get_user_repo),
) -> dict[str, Any]:
    """
    Atualiza a data do último lembrete de 2FA
    """
    current_user.last_2fa_reminder_at = datetime.now(UTC)
    user_repo.update(current_user)

    return {"message": "Lembrete adiado com sucesso.", "success": True}


@router.post("/request-account-deletion", status_code=status.HTTP_200_OK)
async def request_account_deletion(
    request: Request,
    current_user: User = Depends(get_current_active_user_no_terms_check),
    user_repo: UserRepository = Depends(get_user_repo),
):
    """
    Gera um token e envia um e-mail com as instruções para excluir a conta.
    """
    # Gerar token seguro
    deletion_token = email_service.generate_reset_token()
    expires_at = datetime.now(UTC) + timedelta(hours=1)

    # Salvar token no banco
    user_repo.create_token(
        user_id=current_user.id,
        token=deletion_token,
        token_type="account_deletion",
        expires_at=expires_at,
    )

    # Enviar e-mail
    frontend_url = get_frontend_url(request)
    email_sent = email_service.send_account_deletion_email(
        current_user.email,
        current_user.username,
        deletion_token,
        frontend_url=frontend_url,
    )

    if email_sent:
        logger.info(f"Account deletion email sent to user: {current_user.username}")
        return {
            "message": "E-mail de exclusão de conta enviado com sucesso",
            "success": True,
        }
    else:
        logger.error(
            f"Failed to send account deletion email to user: {current_user.username}"
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Falha ao enviar e-mail. Tente novamente mais tarde.",
        )


@router.delete("/me", status_code=status.HTTP_200_OK)
async def delete_current_user(
    request_data: AccountDeletionRequest,
    request: Request,
    response: Response,
    user_repo: UserRepository = Depends(get_user_repo),
):
    """
    Exclui a conta do usuário atual validando o token de exclusão.
    """
    # 1. Validar token
    token_obj = user_repo.get_token(request_data.token)
    if not token_obj or token_obj.token_type != "account_deletion":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Token inválido ou expirado"
        )
    if token_obj.expires_at <= datetime.now(UTC):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Token expirado"
        )

    # 2. Invalidar token
    user_repo.invalidate_token(request_data.token)
    current_user = user_repo.get_by_id(token_obj.user_id)
    if not current_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="User not found"
        )

    # 3. Limpar cookies de sessão
    response.delete_cookie(
        key="authToken", httponly=True, samesite="lax", secure=settings.SECURE_COOKIES
    )
    response.delete_cookie(
        key="refreshToken",
        httponly=True,
        samesite="lax",
        secure=settings.SECURE_COOKIES,
    )

    # 2. Excluir usuário do banco
    # Excluir dados residuais no Qdrant (LGPD)
    try:
        from shared.database.session import SessionLocal

        db_session = SessionLocal()
        try:
            from shared.database.models.chat_type import ChatType

            chat_types = (
                db_session.query(ChatType)
                .filter(ChatType.owner_id == current_user.id)
                .all()
            )
            if chat_types:
                qdrant = QdrantManager()
                for ct in chat_types:
                    try:
                        qdrant.delete_collection(ct.id)
                        logger.info(f"Deleted Qdrant collection for ChatType {ct.id}")
                    except Exception as e:
                        logger.error(f"Failed to delete Qdrant collection {ct.id}: {e}")
        finally:
            db_session.close()
    except Exception as e:
        logger.error(f"Error during LGPD Qdrant cleanup: {e}")

    user_repo.delete(current_user)

    logger.info(f"User account deleted: {current_user.username}")
    return {"message": "Conta excluída com sucesso", "success": True}


@router.get("/me/export", status_code=status.HTTP_200_OK)
async def export_current_user_data(
    current_user: User = Depends(get_current_active_user_no_terms_check),
):
    """
    Exporta os dados pessoais do usuário em formato JSON (Portabilidade LGPD).
    """
    data: dict[str, Any] = {
        "user_info": {
            "id": str(current_user.id),
            "username": current_user.username,
            "email": current_user.email,
            "created_at": current_user.created_at.isoformat()
            if current_user.created_at
            else None,
            "last_login": current_user.last_login.isoformat()
            if current_user.last_login
            else None,
            "level": current_user.level.value,
            "terms_accepted_version": current_user.accepted_terms_version,
            "two_factor_enabled": current_user.two_factor_enabled,
        },
        "chats": [],
        "chat_types_created": [],
    }

    # Serializar chats do usuário
    for chat in current_user.chats:
        chat_data = {
            "id": str(chat.id),
            "title": chat.title,
            "created_at": chat.created_at.isoformat() if chat.created_at else None,
            "messages_count": len(chat.messages),
            "chat_type_id": str(chat.chat_type_id) if chat.chat_type_id else None,
            "messages": [
                {
                    "id": str(msg.id),
                    "role": msg.role,
                    "content": msg.content,
                    "created_at": msg.created_at.isoformat()
                    if msg.created_at
                    else None,
                }
                for msg in chat.messages
            ],
        }
        data["chats"].append(chat_data)

    # Serializar bases de conhecimento criadas
    for ct in current_user.chat_types:
        ct_data = {
            "id": str(ct.id),
            "name": ct.name,
            "description": ct.description,
            "created_at": ct.created_at.isoformat() if ct.created_at else None,
            "is_public": ct.is_public,
            "tags": [tag.tag for tag in ct.tags],
        }
        data["chat_types_created"].append(ct_data)

    return JSONResponse(
        content=data,
        headers={
            "Content-Disposition": f"attachment; filename=export_dados_{current_user.username}.json"
        },
    )
