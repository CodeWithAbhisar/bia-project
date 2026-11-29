from fastapi import APIRouter, Depends, HTTPException, Header, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
from sqlalchemy import func
from jose import JWTError, jwt
from datetime import datetime, timedelta, timezone
from collections import defaultdict, deque
from pydantic import BaseModel, Field
import bcrypt
import hmac
import os
import requests
import secrets
import threading
import time
import uuid
import re

from models.database import get_db, User, EmailOTP
from services.email_service import send_otp_email

# Security Configuration
SECRET_KEY = os.getenv("SECRET_KEY", "super-secret-bi-key")
ALGORITHM = "HS256"
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "686074278877-g6gnoercim8pevjs4mqtkdn3pplhuhbb.apps.googleusercontent.com")

security = HTTPBearer()
router = APIRouter()

_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[str, deque[float]] = defaultdict(deque)


def reset_rate_limiter() -> None:
    """Clears in-memory auth rate-limit buckets (used by automated test suites)."""
    with _RATE_LOCK:
        _RATE_BUCKETS.clear()


def _extract_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        first_hop = forwarded.split(",")[0].strip()
        if first_hop:
            return first_hop
    return request.client.host if request.client else "unknown"


def _enforce_rate_limit(scope: str, key: str, limit: int, window_seconds: int = 900) -> None:
    """Thread-safe sliding-window rate limiter raising HTTP 429 when limit is exceeded."""
    now = time.monotonic()
    cutoff = now - window_seconds
    bucket_key = f"{scope}:{key}"
    with _RATE_LOCK:
        q = _RATE_BUCKETS[bucket_key]
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) >= limit:
            raise HTTPException(
                status_code=429,
                detail="Too many authentication attempts. Please wait a few minutes and try again.",
            )
        q.append(now)

from typing import Optional

EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$")


def _normalize_email(raw_email: str) -> str:
    email = (raw_email or "").strip().lower()
    if not EMAIL_REGEX.fullmatch(email):
        raise HTTPException(status_code=400, detail="Please provide a valid email address.")
    return email


def _create_and_store_otp(email: str, db: Session) -> str:
    """Checks uniqueness, generates a cryptographic 6-digit OTP, and saves it cleanly."""
    if db.query(User).filter(func.lower(User.email) == email).first():
        raise HTTPException(status_code=400, detail="An account with this email already exists.")

    otp = f"{secrets.randbelow(900000) + 100000}"
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)

    db.query(EmailOTP).filter(func.lower(EmailOTP.email) == email).delete(synchronize_session=False)
    db.add(EmailOTP(email=email, otp=otp, expires_at=expires_at))
    db.commit()
    return otp


def validate_password_strength(password: str) -> None:
    if not password or len(password) < 8:
        raise HTTPException(
            status_code=400, 
            detail="Password must be at least 8 characters long."
        )
    if not re.search(r"[A-Z]", password):
        raise HTTPException(
            status_code=400, 
            detail="Password must contain at least one uppercase letter (A-Z)."
        )
    if not re.search(r"[a-z]", password):
        raise HTTPException(
            status_code=400, 
            detail="Password must contain at least one lowercase letter (a-z)."
        )
    if not re.search(r"\d", password):
        raise HTTPException(
            status_code=400, 
            detail="Password must contain at least one number (0-9)."
        )
    if not re.search(r"[!@#$%^&*(),.?\":{}|<>\-_=+[\];/~`]", password):
        raise HTTPException(
            status_code=400, 
            detail="Password must contain at least one special character (!@#$%^&*...)."
        )

class UserAuth(BaseModel):
    email: str
    password: str

class UserRegister(UserAuth):
    full_name: Optional[str] = None
    company: Optional[str] = None

class GoogleAuthRequest(BaseModel):
    credential: str

class SendOTPRequest(BaseModel):
    email: str

class VerifyOTPRequest(BaseModel):
    email: str
    otp: str
    password: str
    full_name: Optional[str] = None
    company: Optional[str] = None

def get_current_user_id(credentials: HTTPAuthorizationCredentials = Depends(security)):
    try:
        payload = jwt.decode(credentials.credentials, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = payload.get("sub")
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid token")
        return int(user_id)
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid token")

@router.post("/api/auth/register")
def register(user: UserRegister, request: Request, db: Session = Depends(get_db)):
    ip = _extract_client_ip(request)
    _enforce_rate_limit("register_ip", ip, limit=10, window_seconds=900)
    email = _normalize_email(user.email)
    _enforce_rate_limit("register_email", email, limit=5, window_seconds=900)
    # 0. Validate strong password requirements
    validate_password_strength(user.password)

    # 1. Check if user already exists (case-insensitive)
    if db.query(User).filter(func.lower(User.email) == email).first():
        raise HTTPException(status_code=400, detail="Email already registered")
    
    # 2. Hash the password
    salt = bcrypt.gensalt()
    hashed_password = bcrypt.hashpw(user.password.encode('utf-8'), salt).decode('utf-8')
    
    # 3. Save to database
    new_user = User(email=email, hashed_password=hashed_password, full_name=user.full_name, company=user.company)
    db.add(new_user)
    db.commit()
    return {"message": "Account created successfully"}

@router.post("/api/auth/login")
def login(user: UserAuth, request: Request, db: Session = Depends(get_db)):
    ip = _extract_client_ip(request)
    _enforce_rate_limit("login_ip", ip, limit=25, window_seconds=900)
    email = _normalize_email(user.email)
    _enforce_rate_limit("login_email", f"{ip}:{email}", limit=10, window_seconds=900)
    db_user = db.query(User).filter(func.lower(User.email) == email).first()
    
    if (
        not db_user
        or not db_user.hashed_password
        or not bcrypt.checkpw(user.password.encode('utf-8'), db_user.hashed_password.encode('utf-8'))
    ):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    
    token = jwt.encode(
        {"sub": str(db_user.id), "exp": datetime.now(timezone.utc) + timedelta(days=1)}, 
        SECRET_KEY, 
        algorithm=ALGORITHM
    )
    return {"access_token": token, "user_id": db_user.id}

@router.post("/api/auth/google")
def google_auth(req: GoogleAuthRequest, db: Session = Depends(get_db)):
    try:
        # Verify token directly with Google's public endpoint
        res = requests.get(f"https://oauth2.googleapis.com/tokeninfo?id_token={req.credential}", timeout=10)
        if res.status_code != 200:
            raise HTTPException(status_code=401, detail="Invalid Google token")
        
        payload = res.json()
        
        # Verify audience matches our Client ID
        if payload.get("aud") != GOOGLE_CLIENT_ID:
            raise HTTPException(status_code=401, detail="Google Client ID mismatch")

        if payload.get("email_verified") in (False, "false", "False"):
            raise HTTPException(status_code=401, detail="Google email is not verified")
            
        raw_email = payload.get("email")
        if not raw_email:
            raise HTTPException(status_code=400, detail="Google token does not contain an email")
        email = _normalize_email(raw_email)
            
        full_name = payload.get("name")
        
        # Check if user already exists (case-insensitive)
        db_user = db.query(User).filter(func.lower(User.email) == email).first()
        if not db_user:
            # Create user for first-time Google sign-in
            salt = bcrypt.gensalt()
            random_pw = bcrypt.hashpw(str(uuid.uuid4()).encode('utf-8'), salt).decode('utf-8')
            db_user = User(
                email=email,
                hashed_password=random_pw,
                full_name=full_name,
                company=None
            )
            db.add(db_user)
            db.commit()
            db.refresh(db_user)
            
        token = jwt.encode(
            {"sub": str(db_user.id), "exp": datetime.now(timezone.utc) + timedelta(days=1)}, 
            SECRET_KEY, 
            algorithm=ALGORITHM
        )
        return {"access_token": token, "user_id": db_user.id}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Google sign-in error: {str(e)}")

@router.post("/api/auth/create-otp")
def create_otp(
    req: SendOTPRequest,
    request: Request,
    x_internal_secret: str = Header(default="", alias="X-Internal-Secret"),
    db: Session = Depends(get_db),
):
    expected_secret = os.getenv("INTERNAL_OTP_SECRET", "").strip()
    if expected_secret:
        if not x_internal_secret or not hmac.compare_digest(x_internal_secret.strip(), expected_secret):
            raise HTTPException(status_code=403, detail="Unauthorized internal OTP request.")

    ip = _extract_client_ip(request)
    _enforce_rate_limit("otp_ip", ip, limit=20, window_seconds=900)
    email = _normalize_email(req.email)
    _enforce_rate_limit("otp_email", email, limit=5, window_seconds=900)
    otp = _create_and_store_otp(email, db)
    return {"otp": otp}


@router.post("/api/auth/send-otp")
def send_otp(req: SendOTPRequest, request: Request, db: Session = Depends(get_db)):
    ip = _extract_client_ip(request)
    _enforce_rate_limit("otp_ip", ip, limit=20, window_seconds=900)
    email = _normalize_email(req.email)
    _enforce_rate_limit("otp_email", email, limit=5, window_seconds=900)
    otp = _create_and_store_otp(email, db)

    success, err_msg = send_otp_email(email, otp)
    if not success:
        raise HTTPException(status_code=500, detail=f"Failed to deliver verification code: {err_msg}")

    return {"message": "Verification code sent to your email."}


@router.post("/api/auth/verify-otp")
def verify_otp(req: VerifyOTPRequest, request: Request, db: Session = Depends(get_db)):
    ip = _extract_client_ip(request)
    _enforce_rate_limit("verify_ip", ip, limit=20, window_seconds=900)
    email = _normalize_email(req.email)
    _enforce_rate_limit("verify_email", email, limit=10, window_seconds=900)
    otp_code = req.otp.strip()
    
    # 0. Validate strong password requirements
    validate_password_strength(req.password)
    
    # 1. Check if user already exists (case-insensitive)
    if db.query(User).filter(func.lower(User.email) == email).first():
        raise HTTPException(status_code=400, detail="Email already registered.")
        
    # 2. Find and validate OTP
    record = db.query(EmailOTP).filter(func.lower(EmailOTP.email) == email, EmailOTP.otp == otp_code).first()
    if not record:
        raise HTTPException(status_code=400, detail="Invalid verification code. Please double-check the code sent to your email.")
        
    # 3. Check expiration
    exp = record.expires_at
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    if exp < datetime.now(timezone.utc):
        db.delete(record)
        db.commit()
        raise HTTPException(status_code=400, detail="Verification code has expired. Please request a new one.")
        
    # 4. Delete used OTP
    db.delete(record)
    
    # 5. Create new user
    salt = bcrypt.gensalt()
    hashed_password = bcrypt.hashpw(req.password.encode('utf-8'), salt).decode('utf-8')
    new_user = User(
        email=email,
        hashed_password=hashed_password,
        full_name=req.full_name,
        company=req.company
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    
    token = jwt.encode(
        {"sub": str(new_user.id), "exp": datetime.now(timezone.utc) + timedelta(days=1)}, 
        SECRET_KEY, 
        algorithm=ALGORITHM
    )
    return {"access_token": token, "user_id": new_user.id}

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str

@router.post("/api/auth/change-password")
def change_password(
    req: ChangePasswordRequest,
    user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db)
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    if not user.hashed_password or not bcrypt.checkpw(req.current_password.encode('utf-8'), user.hashed_password.encode('utf-8')):
        raise HTTPException(status_code=400, detail="Current password is incorrect.")
        
    validate_password_strength(req.new_password)
    
    salt = bcrypt.gensalt()
    user.hashed_password = bcrypt.hashpw(req.new_password.encode('utf-8'), salt).decode('utf-8')
    db.commit()
    return {"status": "success", "message": "Password updated successfully."}
