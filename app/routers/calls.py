from fastapi import APIRouter, WebSocket, WebSocketDisconnect
import json

from app.dependencies import websocket_authorized

router = APIRouter()


class CallManager:
    def __init__(self):
        # {user_id: websocket}
        self.connections: dict = {}

    async def connect(self, user_id: int, websocket: WebSocket):
        await websocket.accept()
        self.connections[user_id] = websocket

    def disconnect(self, user_id: int, websocket: WebSocket):
        # Ne pas retirer une connexion plus récente du même utilisateur (reconnexion)
        if self.connections.get(user_id) is websocket:
            del self.connections[user_id]

    async def relay(self, to_user: int, message: dict):
        websocket = self.connections.get(to_user)
        if websocket is None:
            return False
        try:
            await websocket.send_text(json.dumps(message))
            return True
        except Exception:
            self.disconnect(to_user, websocket)
            return False

    async def close_user(self, user_id: int):
        websocket = self.connections.pop(user_id, None)
        if websocket is not None:
            try:
                await websocket.close(code=1008)
            except Exception:
                pass  # déjà fermé


call_manager = CallManager()


@router.websocket("/ws/{user_id}")
async def call_signaling(websocket: WebSocket, user_id: int):
    if not await websocket_authorized(websocket, user_id):
        await websocket.close(code=1008)
        return
    await call_manager.connect(user_id, websocket)
    try:
        while True:
            raw = await websocket.receive_text()
            msg = json.loads(raw)
            # Chaque message a un champ "to" (destinataire) et "type"
            to_user = msg.get("to")
            msg["from"] = user_id
            if to_user is not None:
                delivered = await call_manager.relay(int(to_user), msg)
                # Si le destinataire n'est pas connecté, on informe l'appelant
                if not delivered and msg.get("type") == "call_invite":
                    await websocket.send_text(json.dumps({
                        "type": "call_unavailable",
                        "from": to_user,
                    }))
    except WebSocketDisconnect:
        call_manager.disconnect(user_id, websocket)
    except Exception as e:
        print(f"Call signaling error: {e}")
        call_manager.disconnect(user_id, websocket)