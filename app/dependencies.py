from fastapi import Depends, HTTPException, WebSocket
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.user import User
import jwt
import os

from app.database import AsyncSessionLocal

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/verify_code")
async def get_db():
    async with AsyncSessionLocal() as session:
        yield session

#retourne l'utilisateur du token, ou None si le token est invalide
async def get_user_from_token(token: str, db: AsyncSession):
    try:
        payload = jwt.decode(token, os.getenv("SECRET_KEY"), algorithms=["HS256"])
    except jwt.InvalidTokenError:
        return None
    result = await db.execute(select(User).where(User.id == payload.get("user_id")))
    return result.scalar_one_or_none()

#WebSocket : le header Authorization doit contenir le token de user_id
async def websocket_authorized(websocket: WebSocket, user_id: int) -> bool:
    scheme, _, token = websocket.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return False
    async with AsyncSessionLocal() as db:
        user = await get_user_from_token(token, db)
    return user is not None and user.id == user_id

async def get_current_user(token: str = Depends(oauth2_scheme), db: AsyncSession = Depends(get_db)):
    db_user = await get_user_from_token(token, db)
    if db_user is None:
        raise HTTPException(status_code=401, detail="Invalid token")
    return db_user
