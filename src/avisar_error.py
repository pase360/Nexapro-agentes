import sys
from .comun import tg_enviar

tg_enviar("⚠️ " + " ".join(sys.argv[1:]))
