"""Garde une connexion WebSocket ouverte : reconnexion automatique après une coupure."""
import time

MAX_DELAY = 30


def run_with_reconnect(ws, keep_going):
    """Bloquant, à lancer dans un thread. S'arrête quand keep_going() devient faux."""
    delay = 1
    while keep_going():
        started = time.monotonic()
        # Le ping détecte les coupures silencieuses (wifi perdu, veille du PC)
        ws.run_forever(ping_interval=25, ping_timeout=10)
        # Une connexion qui a tenu remet l'attente au minimum
        if time.monotonic() - started > 60:
            delay = 1
        deadline = time.monotonic() + delay
        while keep_going() and time.monotonic() < deadline:
            time.sleep(0.2)
        delay = min(delay * 2, MAX_DELAY)
