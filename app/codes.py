"""Génération et vérification des codes de connexion à 6 chiffres.

Pas de fournisseur SMS (Twilio, etc.) pour l'instant : le code est simplement
généré, affiché dans les logs du serveur et renvoyé dans la réponse API en mode
dev pour pouvoir tester l'interface. À remplacer par un vrai envoi SMS plus tard.
"""
import secrets
from datetime import datetime, timedelta

from sqlalchemy import select, delete

from app.models.verification import PhoneCode

CODE_TTL_MINUTES = 10

# Anti-bruteforce, par numéro (indépendant de l'IP, qui peut être falsifiée)
MAX_ATTEMPTS_PER_CODE = 5
MAX_FAILURES_PER_HOUR = 15

# {(phone, purpose): [(date de l'erreur, date de création du code visé), ...]} — en mémoire, une seule instance
_failures: dict = {}


def _recent_failures(key) -> list:
    limit = datetime.now() - timedelta(hours=1)
    recent = [f for f in _failures.get(key, []) if f[0] > limit]
    if recent:
        _failures[key] = recent
    else:
        _failures.pop(key, None)
    return recent


async def create_code(db, phone: str, purpose: str = "login") -> str:
    """Génère un code, remplace tout code précédent pour ce (phone, purpose)."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    await db.execute(
        delete(PhoneCode).where(
            (PhoneCode.phone == phone) & (PhoneCode.purpose == purpose)
        )
    )
    db.add(PhoneCode(
        phone=phone,
        code=code,
        purpose=purpose,
        expires_at=datetime.now() + timedelta(minutes=CODE_TTL_MINUTES),
    ))
    await db.commit()
    # En attendant un vrai SMS : on log le code côté serveur.
    print(f"[DEV] Code de vérification pour {phone} ({purpose}) : {code}")
    return code


async def verify_code(db, phone: str, code: str, purpose: str = "login") -> bool:
    """Vérifie un code et le consomme (suppression) s'il est valide.

    Après trop d'erreurs, le code est supprimé et il faut en redemander un.
    """
    key = (phone, purpose)
    res = await db.execute(
        select(PhoneCode).where(
            (PhoneCode.phone == phone) & (PhoneCode.purpose == purpose)
        )
    )
    pc = res.scalar_one_or_none()
    if pc is None:
        return False
    if pc.expires_at < datetime.now():
        await db.execute(delete(PhoneCode).where(PhoneCode.id == pc.id))
        await db.commit()
        return False
    # Pas de await entre ce contrôle et l'ajout de l'erreur : des essais
    # simultanés ne peuvent pas dépasser la limite.
    failures = _recent_failures(key)
    if len(failures) >= MAX_FAILURES_PER_HOUR:
        return False
    attempts = sum(1 for _, created_at in failures if created_at == pc.created_at)
    if attempts >= MAX_ATTEMPTS_PER_CODE:
        return False
    if not secrets.compare_digest(pc.code.encode(), code.strip().encode()):
        _failures.setdefault(key, []).append((datetime.now(), pc.created_at))
        if attempts + 1 >= MAX_ATTEMPTS_PER_CODE:
            await db.execute(delete(PhoneCode).where(PhoneCode.id == pc.id))
            await db.commit()
        return False
    _failures.pop(key, None)
    await db.execute(delete(PhoneCode).where(PhoneCode.id == pc.id))
    await db.commit()
    return True
