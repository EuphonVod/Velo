from fastapi import APIRouter, WebSocket, Depends
from sqlalchemy import or_, select, delete
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import AsyncSessionLocal
from app.dependencies import get_db
from fastapi import APIRouter, WebSocket, Depends
from sqlalchemy import or_, select, and_
from sqlalchemy.ext.asyncio import AsyncSession
from datetime import datetime

from app.database import AsyncSessionLocal
from app.dependencies import get_db
from app.models.group import GroupMessage
from app.models.message import Message
from app.models.user import User
from pydantic import BaseModel
from app.dependencies import get_current_user, get_db, websocket_authorized
import os
import uuid
from fastapi import UploadFile, File, HTTPException
from fastapi.responses import FileResponse

from app.schemas.user import NukeMessages
from app.codes import verify_code
from app.routers.calls import call_manager

router = APIRouter()

class MarkReadData(BaseModel):
    other_user_id: int

UPLOAD_DIR = "uploads_files"
os.makedirs(UPLOAD_DIR, exist_ok=True)

async def _update_last_seen(user_id: int):
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(User).where(User.id == user_id))
        u = result.scalar_one_or_none()
        if u:
            u.last_seen = datetime.now()
            await db.commit()

@router.websocket("/ws/{user_id}")
async def websocket_endpoint(websocket: WebSocket, user_id: int):
    if not await websocket_authorized(websocket, user_id):
        await websocket.close(code=1008)
        return
    await manager.connect(user_id, websocket)
    await _update_last_seen(user_id)
    try:
        while True:
            data = await websocket.receive_text()
            receiver_id, message = data.split(":", 1)
            #les signaux typing ne sont pas saved
            if message == "[TYPING]" or message == "[STOP_TYPING]":
                await manager.send_to_user(int(receiver_id), f"{user_id}:{message}")
                continue
            async with AsyncSessionLocal() as db:
                new_message = Message(
                    sender_id=user_id,
                    receiver_id=int(receiver_id),
                    content=message
                )
                db.add(new_message)
                await db.commit()
                await db.refresh(new_message)
                new_id = new_message.id
            await manager.send_to_user(int(receiver_id), f"{user_id}:{message}")
            await manager.send_to_user(user_id, f"[NEWID]{new_id}|{message}")
    except Exception as e:
        print(f"Erreur: {e}")
        manager.disconnect(user_id, websocket)
        await _update_last_seen(user_id)

async def _is_group_member(group_id: int, user_id: int) -> bool:
    from app.models.group import GroupMember
    async with AsyncSessionLocal() as db:
        res = await db.execute(
            select(GroupMember).where(
                (GroupMember.group_id == group_id) &
                (GroupMember.user_id == user_id)
            )
        )
        return res.scalar_one_or_none() is not None

@router.websocket("/group_ws/{group_id}/{user_id}")
async def group_websocket(websocket: WebSocket, group_id: int, user_id: int):
    if not await websocket_authorized(websocket, user_id) or not await _is_group_member(group_id, user_id):
        await websocket.close(code=1008)
        return
    await group_manager.connect(group_id, user_id, websocket)
    try:
        while True:
            data = await websocket.receive_text()
            if not await _is_group_member(group_id, user_id):
                group_manager.disconnect(group_id, user_id, websocket)
                await websocket.close()
                break
            if data.startswith("[EDIT]") or data.startswith("[DELETE]"):
                await group_manager.broadcast(group_id, f"__SIGNAL__:{data}")
                continue
            from app.models.group import GroupMessage
            async with AsyncSessionLocal() as db:
                gm = GroupMessage(group_id=group_id, sender_id=user_id, content=data)
                db.add(gm)
                await db.commit()
                await db.refresh(gm)
                new_id = gm.id
            async with AsyncSessionLocal() as db:
                res = await db.execute(select(User).where(User.id == user_id))
                u = res.scalar_one_or_none()
                sender_name = u.username if u else "?"
            await group_manager.broadcast(group_id, f"{sender_name}|{new_id}:{data}")
    except Exception as e:
        print(f"Group WS error: {e}")
        group_manager.disconnect(group_id, user_id, websocket)

#tous les messages de l'utilisateur connecté
@router.get("/history/{user_id}")
async def get_history(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    if user_id != current_user.id:
        raise HTTPException(403, "Not your messages")
    result = await db.execute(
        select(Message).where(
            or_(
                Message.sender_id == user_id,
                Message.receiver_id == user_id
            )
        )
    )
    return result.scalars().all()

@router.post("/mark_read")
async def mark_read(data: MarkReadData, db: AsyncSession = Depends(get_db), current_user=Depends(get_current_user)):
    from sqlalchemy import update
    my_id = current_user.id
    await db.execute(
        update(Message)
        .where(
            (Message.sender_id == data.other_user_id) &
            (Message.receiver_id == my_id) &
            (Message.is_read == False)
        )
        .values(is_read=True)
    )
    await db.commit()
    await manager.send_to_user(data.other_user_id, f"[READ]{my_id}")
    return {"status": "ok"}

@router.post("/upload_file")
async def upload_file(file: UploadFile = File(...), current_user=Depends(get_current_user)):
    ext = os.path.splitext(file.filename)[1].lower()
    safe_name = f"{uuid.uuid4().hex}{ext}"
    path = os.path.join(UPLOAD_DIR, safe_name)
    content = await file.read()
    with open(path, "wb") as f:
        f.write(content)
    #determiner type de file
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        ftype = "image"
    elif ext in (".mp4", ".webm", ".mov", ".avi", ".mkv"):
        ftype = "video"
    else:
        ftype = "file"
    return {
        "url": f"/chat/file/{safe_name}",
        "type": ftype,
        "name": file.filename,
    }

@router.get("/file/{filename}")
async def get_file(filename: str):
    path = os.path.join(UPLOAD_DIR, filename)
    if not os.path.exists(path):
        raise HTTPException(404, "Not found")
    return FileResponse(path)

@router.get("/conversation/{other_user_id}")
async def get_conversation(
    other_user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    result = await db.execute(
        select(Message).where(
            or_(
                and_(Message.sender_id == current_user.id, Message.receiver_id == other_user_id),
                and_(Message.sender_id == other_user_id, Message.receiver_id == current_user.id),
            )
        ).order_by(Message.created_at)
    )
    return result.scalars().all()

class EditMessageData(BaseModel):
    message_id: int
    new_content: str

class DeleteMessageData(BaseModel):
    message_id: int


@router.post("/edit_message")
async def edit_message(
    data: EditMessageData,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    my_id = current_user.id
    result = await db.execute(select(Message).where(Message.id == data.message_id))
    msg = result.scalar_one_or_none()
    if not msg:
        raise HTTPException(404, "Message not found")
    if msg.sender_id != my_id:
        raise HTTPException(403, "Not your message")
    msg.content = data.new_content
    msg.edited = True
    receiver_id = msg.receiver_id
    await db.commit()
    #previens autre user que msg edited
    await manager.send_to_user(receiver_id, f"[EDIT]{data.message_id}|{data.new_content}")
    return {"status": "ok"}


@router.post("/delete_message")
async def delete_message(
    data: DeleteMessageData,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    my_id = current_user.id
    result = await db.execute(select(Message).where(Message.id == data.message_id))
    msg = result.scalar_one_or_none()
    if not msg:
        raise HTTPException(404, "Message not found")
    if msg.sender_id != my_id:
        raise HTTPException(403, "Not your message")
    receiver_id = msg.receiver_id
    await db.delete(msg)
    await db.commit()
    #previens autre user que msg supprimer
    await manager.send_to_user(receiver_id, f"[DELETE]{data.message_id}")
    return {"status": "ok"}

@router.post("/nuke_messages")
async def nuke_messages(
        data: NukeMessages,
        db: AsyncSession = Depends(get_db),
        current_user=Depends(get_current_user),
):
    my_id = current_user.id
    # Confirmation par code reçu sur le téléphone
    if not await verify_code(db, current_user.phone, data.code, purpose="nuke_messages"):
        raise HTTPException(status_code=401, detail="Invalid or expired code")
    # Suppression en masse : DM + messages de groupe
    dm = await db.execute(delete(Message).where(Message.sender_id == my_id))
    gm = await db.execute(delete(GroupMessage).where(GroupMessage.sender_id == my_id))
    await db.commit()
    return {"status": "ok", "deleted": dm.rowcount + gm.rowcount}


async def _close_quietly(websocket: WebSocket):
    try:
        await websocket.close(code=1008)
    except Exception:
        pass  # déjà fermé

#gestionnaire de connexion
class ConnectionManager:
    def __init__(self):
        self.active_connections: dict = {}

    async def connect(self, user_id: int, websocket: WebSocket):
        await websocket.accept()
        self.active_connections[user_id] = websocket

    def disconnect(self, user_id: int, websocket: WebSocket):
        #ne pas retirer une connexion plus récente du même user (reconnexion)
        if self.active_connections.get(user_id) is websocket:
            del self.active_connections[user_id]

    async def send_to_user(self, user_id: int, message: str):
        websocket = self.active_connections.get(user_id)
        if websocket is None:
            return
        try:
            await websocket.send_text(message)
        except Exception:
            #destinataire parti : ne pas couper l'expéditeur, le message est en base
            self.disconnect(user_id, websocket)

    async def close_user(self, user_id: int):
        websocket = self.active_connections.pop(user_id, None)
        if websocket is not None:
            await _close_quietly(websocket)

manager = ConnectionManager()

#gestionnaire de connexions pour les groups
class GroupConnectionManager:
    def __init__(self):
        # {group_id: {user_id: websocket}}
        self.groups: dict = {}

    async def connect(self, group_id: int, user_id: int, websocket: WebSocket):
        await websocket.accept()
        if group_id not in self.groups:
            self.groups[group_id] = {}
        self.groups[group_id][user_id] = websocket

    def disconnect(self, group_id: int, user_id: int, websocket: WebSocket):
        members = self.groups.get(group_id, {})
        if members.get(user_id) is websocket:
            del members[user_id]
        if not members:
            self.groups.pop(group_id, None)

    async def broadcast(self, group_id: int, message: str):
        #copie : la liste peut changer pendant l'envoi
        for user_id, ws in list(self.groups.get(group_id, {}).items()):
            try:
                await ws.send_text(message)
            except Exception:
                self.disconnect(group_id, user_id, ws)

    #coupe le direct d'un membre exclu, banni ou parti
    async def close_member(self, group_id: int, user_id: int):
        websocket = self.groups.get(group_id, {}).get(user_id)
        if websocket is not None:
            self.disconnect(group_id, user_id, websocket)
            await _close_quietly(websocket)

    async def close_group(self, group_id: int):
        for user_id in list(self.groups.get(group_id, {})):
            await self.close_member(group_id, user_id)

    async def close_user(self, user_id: int):
        for group_id in list(self.groups):
            await self.close_member(group_id, user_id)

group_manager = GroupConnectionManager()

#compte supprimé ou banni : coupe chat, groupes et appels
async def close_user_connections(user_id: int):
    await manager.close_user(user_id)
    await group_manager.close_user(user_id)
    await call_manager.close_user(user_id)
