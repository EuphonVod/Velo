from fastapi import APIRouter, Depends, HTTPException, WebSocket
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_
from datetime import datetime, timedelta
from pydantic import BaseModel
from typing import Optional

from app.database import AsyncSessionLocal
from app.dependencies import get_current_user, get_db
from app.models.user import User
from app.routers.chat import group_manager
from app.models.group import Group, GroupMember, GroupMessage, GroupBannedIP
from app.models.group import Group, GroupMember, GroupMessage, GroupInvite, GroupBan


router = APIRouter()


#schemas
class GroupCreate(BaseModel):
    name: str
    is_private: bool = False
    bio: str = ""


class GroupUpdate(BaseModel):
    name: Optional[str] = None
    bio: Optional[str] = None
    avatar_url: Optional[str] = None

class GroupAction(BaseModel):
    user_id: int

class GroupOut(BaseModel):
    id: int
    name: str
    bio: str = ""
    avatar_url: str = ""
    is_private: bool
    owner_id: int
    created_at: datetime
    model_config = {"from_attributes": True}


class MemberOut(BaseModel):
    user_id: int
    username: str
    avatar_url: str = ""
    slug: str = ""
    role: str

class ModAction(BaseModel):
    user_id: int


class BanAction(BaseModel):
    user_id: int
    days: int = 0  #0 = permanent


async def _get_role(db, group_id, user_id):
    res = await db.execute(
        select(GroupMember).where(and_(
            GroupMember.group_id == group_id,
            GroupMember.user_id == user_id,
        ))
    )
    m = res.scalar_one_or_none()
    return m.role if m else None

async def _is_banned(db, group_id, user_id):
    res = await db.execute(
        select(GroupBan).where(and_(
            GroupBan.group_id == group_id,
            GroupBan.user_id == user_id,
        ))
    )
    ban = res.scalar_one_or_none()
    if not ban:
        return False
    if ban.until is None:
        return True
    if ban.until < datetime.now():
        await db.delete(ban)
        await db.commit()
        return False
    return True


#create group
@router.post("/create", response_model=GroupOut)
async def create_group(
    data: GroupCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    owner_id = current_user.id
    g = Group(
        name=data.name,
        bio=data.bio,
        is_private=data.is_private,
        owner_id=owner_id,
    )
    db.add(g)
    await db.commit()
    await db.refresh(g)
    group_id = g.id
    member = GroupMember(group_id=group_id, user_id=owner_id, role="owner")
    db.add(member)
    await db.commit()
    await db.refresh(g)
    return g


#mes groupes
@router.get("/my", response_model=list[GroupOut])
async def my_groups(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(GroupMember).where(GroupMember.user_id == current_user.id)
    )
    group_ids = [m.group_id for m in result.scalars().all()]
    if not group_ids:
        return []
    res = await db.execute(select(Group).where(Group.id.in_(group_ids)))
    return res.scalars().all()


#detail d'un grp
@router.get("/{group_id}", response_model=GroupOut)
async def get_group(
    group_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(Group).where(Group.id == group_id))
    g = res.scalar_one_or_none()
    if not g:
        raise HTTPException(404, "Group not found")
    return g


#membre d'un grp
@router.get("/{group_id}/members", response_model=list[MemberOut])
async def group_members(
    group_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(GroupMember).where(GroupMember.group_id == group_id)
    )
    members = res.scalars().all()
    out = []
    for m in members:
        ures = await db.execute(select(User).where(User.id == m.user_id))
        u = ures.scalar_one_or_none()
        if u:
            out.append({
                "user_id": m.user_id,
                "role": m.role,
                "username": u.username,
                "slug": u.slug or "",
                "avatar_url": u.avatar_url or "",
            })
    return out


#historique msg du grp
@router.get("/{group_id}/history")
async def group_history(
    group_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if await _get_role(db, group_id, current_user.id) is None:
        raise HTTPException(403, "Not a member")
    res = await db.execute(
        select(GroupMessage).where(GroupMessage.group_id == group_id)
        .order_by(GroupMessage.created_at)
    )
    msgs = res.scalars().all()
    out = []
    for m in msgs:
        ures = await db.execute(select(User).where(User.id == m.sender_id))
        u = ures.scalar_one_or_none()
        out.append({
            "id": m.id,
            "sender_id": m.sender_id,
            "sender_name": u.username if u else "?",
            "content": m.content,
            "edited": getattr(m, "edited", False),
        })
    return out

#leave un grp
@router.post("/{group_id}/leave")
async def leave_group(
    group_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(GroupMember).where(and_(
            GroupMember.group_id == group_id,
            GroupMember.user_id == current_user.id,
        ))
    )
    m = res.scalar_one_or_none()
    if m:
        if m.role == "owner":
            raise HTTPException(400, "Owner cannot leave. Delete the group instead.")
        await db.delete(m)
        await db.commit()
        await group_manager.close_member(group_id, current_user.id)
    return {"status": "left"}


#modifier grp si admin/owner
@router.patch("/{group_id}", response_model=GroupOut)
async def update_group(
    group_id: int,
    data: GroupUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    #verifie role (owner/admin)
    res = await db.execute(
        select(GroupMember).where(and_(
            GroupMember.group_id == group_id,
            GroupMember.user_id == current_user.id,
        ))
    )
    m = res.scalar_one_or_none()
    if not m or m.role not in ("owner", "admin"):
        raise HTTPException(403, "Not allowed")
    gres = await db.execute(select(Group).where(Group.id == group_id))
    g = gres.scalar_one_or_none()
    if not g:
        raise HTTPException(404, "Group not found")
    if data.name is not None: g.name = data.name
    if data.bio is not None: g.bio = data.bio
    if data.avatar_url is not None: g.avatar_url = data.avatar_url
    await db.commit()
    await db.refresh(g)
    return g

#recherche grp public par nom
@router.get("/search/public", response_model=list[GroupOut])
async def search_public_groups(
    q: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    q = q.strip().lower()
    if not q:
        return []
    res = await db.execute(
        select(Group).where(and_(
            Group.is_private == False,
            Group.name.ilike(f"%{q}%"),
        )).limit(20)
    )
    return res.scalars().all()


#join public grp
@router.post("/{group_id}/join")
async def join_group(
    group_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    gres = await db.execute(select(Group).where(Group.id == group_id))
    g = gres.scalar_one_or_none()
    if not g:
        raise HTTPException(404, "Group not found")
    if g.is_private:
        raise HTTPException(403, "This group is private, you need an invitation")
    if await _is_banned(db, group_id, current_user.id):
        raise HTTPException(403, "You are banned from this group")
    if current_user.ip:
        ip_ban = await db.execute(
            select(GroupBannedIP).where(and_(
                GroupBannedIP.group_id == group_id,
                GroupBannedIP.ip == current_user.ip,
            ))
        )
        if ip_ban.scalar_one_or_none():
            raise HTTPException(403, "You are banned from this group")
    #deja membre du grp?
    existing = await db.execute(
        select(GroupMember).where(and_(
            GroupMember.group_id == group_id,
            GroupMember.user_id == current_user.id,
        ))
    )
    if existing.scalar_one_or_none():
        return {"status": "already_member"}
    m = GroupMember(group_id=group_id, user_id=current_user.id, role="member")
    db.add(m)
    await db.commit()
    return {"status": "joined"}

#inviter qqn dans grp privé si admin/owner
@router.post("/{group_id}/invite")
async def invite_to_group(
    group_id: int,
    data: GroupAction,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(GroupMember).where(and_(
            GroupMember.group_id == group_id,
            GroupMember.user_id == current_user.id,
        ))
    )
    m = res.scalar_one_or_none()
    if not m or m.role not in ("owner", "admin"):
        raise HTTPException(403, "Only owner/admin can invite")
    #deja membre?
    ex = await db.execute(
        select(GroupMember).where(and_(
            GroupMember.group_id == group_id,
            GroupMember.user_id == data.user_id,
        ))
    )
    if ex.scalar_one_or_none():
        raise HTTPException(400, "Already a member")
    #envoie invite grp en dm
    from app.models.message import Message
    invite_msg = Message(
        sender_id=current_user.id,
        receiver_id=data.user_id,
        content=f"[GROUP_INVITE]{group_id}",
    )
    db.add(invite_msg)
    await db.commit()
    return {"status": "invited"}


#mes invites recu
@router.get("/invites/mine")
async def my_invites(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(GroupInvite).where(GroupInvite.invited_user_id == current_user.id)
    )
    out = []
    for inv in res.scalars().all():
        gres = await db.execute(select(Group).where(Group.id == inv.group_id))
        g = gres.scalar_one_or_none()
        if g:
            out.append({
                "invite_id": inv.id, "group_id": g.id,
                "group_name": g.name, "avatar_url": g.avatar_url or "",
            })
    return out


#accept invite grp private
@router.post("/invites/{invite_id}/accept")
async def accept_invite(
    invite_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(GroupInvite).where(GroupInvite.id == invite_id))
    inv = res.scalar_one_or_none()
    if not inv or inv.invited_user_id != current_user.id:
        raise HTTPException(404, "Invite not found")
    m = GroupMember(group_id=inv.group_id, user_id=current_user.id, role="member")
    db.add(m)
    await db.delete(inv)
    await db.commit()
    return {"status": "joined"}


#refuser invite
@router.post("/invites/{invite_id}/decline")
async def decline_invite(
    invite_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(GroupInvite).where(GroupInvite.id == invite_id))
    inv = res.scalar_one_or_none()
    if inv and inv.invited_user_id == current_user.id:
        await db.delete(inv)
        await db.commit()
    return {"status": "declined"}

@router.post("/{group_id}/join_invited")
async def join_invited(
    group_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if await _is_banned(db, group_id, current_user.id):
        raise HTTPException(403, "You are banned from this group")
    if current_user.ip:
        ip_ban = await db.execute(
            select(GroupBannedIP).where(and_(
                GroupBannedIP.group_id == group_id,
                GroupBannedIP.ip == current_user.ip,
            ))
        )
        if ip_ban.scalar_one_or_none():
            raise HTTPException(403, "You are banned from this group")
    #deja membre?
    ex = await db.execute(
        select(GroupMember).where(and_(
            GroupMember.group_id == group_id,
            GroupMember.user_id == current_user.id,
        ))
    )
    if ex.scalar_one_or_none():
        return {"status": "already_member"}
    m = GroupMember(group_id=group_id, user_id=current_user.id, role="member")
    db.add(m)
    await db.commit()
    return {"status": "joined"}

#promouvoir admin
@router.post("/{group_id}/promote")
async def promote(
    group_id: int, data: ModAction,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    my_role = await _get_role(db, group_id, current_user.id)
    if my_role != "owner":
        raise HTTPException(403, "Only owner can promote")
    res = await db.execute(
        select(GroupMember).where(and_(
            GroupMember.group_id == group_id,
            GroupMember.user_id == data.user_id,
        ))
    )
    m = res.scalar_one_or_none()
    if not m:
        raise HTTPException(404, "Member not found")
    m.role = "admin"
    await db.commit()
    return {"status": "promoted"}


#retrograder (seulement owner)
@router.post("/{group_id}/demote")
async def demote(
    group_id: int, data: ModAction,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    my_role = await _get_role(db, group_id, current_user.id)
    if my_role != "owner":
        raise HTTPException(403, "Only owner can demote")
    res = await db.execute(
        select(GroupMember).where(and_(
            GroupMember.group_id == group_id,
            GroupMember.user_id == data.user_id,
        ))
    )
    m = res.scalar_one_or_none()
    if m: m.role = "member"; await db.commit()
    return {"status": "demoted"}


#kick someone
@router.post("/{group_id}/kick")
async def kick(
    group_id: int, data: ModAction,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    my_role = await _get_role(db, group_id, current_user.id)
    target_role = await _get_role(db, group_id, data.user_id)
    if my_role not in ("owner", "admin"):
        raise HTTPException(403, "Not allowed")
    if target_role == "owner":
        raise HTTPException(403, "Cannot kick the owner")
    if my_role == "admin" and target_role == "admin":
        raise HTTPException(403, "Admins cannot kick other admins")
    res = await db.execute(
        select(GroupMember).where(and_(
            GroupMember.group_id == group_id,
            GroupMember.user_id == data.user_id,
        ))
    )
    m = res.scalar_one_or_none()
    if m: await db.delete(m); await db.commit()
    await group_manager.close_member(group_id, data.user_id)
    return {"status": "kicked"}


#ban someone
@router.post("/{group_id}/ban")
async def ban(
    group_id: int, data: BanAction,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    my_role = await _get_role(db, group_id, current_user.id)
    target_role = await _get_role(db, group_id, data.user_id)
    if my_role not in ("owner", "admin"):
        raise HTTPException(403, "Not allowed")
    if target_role == "owner":
        raise HTTPException(403, "Cannot ban the owner")
    if my_role == "admin" and target_role == "admin":
        raise HTTPException(403, "Admins cannot ban other admins")
    #remove from friend list
    res = await db.execute(
        select(GroupMember).where(and_(
            GroupMember.group_id == group_id,
            GroupMember.user_id == data.user_id,
        ))
    )
    m = res.scalar_one_or_none()
    if m: await db.delete(m)
    #create ban
    until = None
    if data.days > 0:
        until = datetime.now() + timedelta(days=data.days)
    target_res = await db.execute(select(User).where(User.id == data.user_id))
    target_user = target_res.scalar_one_or_none()
    if target_user and target_user.ip:
        # Vérifie si cette IP n'est pas déjà bannie de ce groupe
        existing_ban = await db.execute(
            select(GroupBannedIP).where(and_(
                GroupBannedIP.group_id == group_id,
                GroupBannedIP.ip == target_user.ip,
            ))
        )
        if not existing_ban.scalar_one_or_none():
            db.add(GroupBannedIP(group_id=group_id, ip=target_user.ip))
    b = GroupBan(group_id=group_id, user_id=data.user_id, until=until)
    db.add(b)
    await db.commit()
    await group_manager.close_member(group_id, data.user_id)
    return {"status": "banned"}

class GroupEditData(BaseModel):
    message_id: int
    new_content: str

class GroupDeleteData(BaseModel):
    message_id: int


@router.post("/{group_id}/edit_message")
async def edit_group_message(
    group_id: int,
    data: GroupEditData,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    my_id = current_user.id
    res = await db.execute(select(GroupMessage).where(GroupMessage.id == data.message_id))
    msg = res.scalar_one_or_none()
    if not msg:
        raise HTTPException(404, "Message not found")
    if msg.sender_id != my_id:
        raise HTTPException(403, "Not your message")
    msg.content = data.new_content
    msg.edited = True
    await db.commit()
    return {"status": "ok"}


@router.post("/{group_id}/delete_message")
async def delete_group_message(
    group_id: int,
    data: GroupDeleteData,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    my_id = current_user.id
    res = await db.execute(select(GroupMessage).where(GroupMessage.id == data.message_id))
    msg = res.scalar_one_or_none()
    if not msg:
        raise HTTPException(404, "Message not found")
    if msg.sender_id != my_id:
        raise HTTPException(403, "Not your message")
    await db.delete(msg)
    await db.commit()
    return {"status": "ok"}